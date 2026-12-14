#!/usr/bin/env bash
#
# Phase 3 end-to-end check: a COG and a Zarr variable through XYZ,
# TileJSON, WMTS and OGC API - Tiles. This is docs/plan.md's Phase 3
# check, minus the parts only a human can do (desktop GIS, Task 19) --
# the same scoping phase2-check.sh already applies to the Phase 2 check.
#
# Checks (task-18-brief.md, verbatim numbering):
#
#   1. GET /raster/global-data/ftw-raster-2024/natural/tilejson.json; assert `tileSize`
#      256, `scheme` "xyz", `bounds` present, and NO `lambda-url`
#      substring anywhere in the raw document body (contracts.md §17:
#      "info's self-links are built from PUBLIC_BASE, never from the
#      function URL host").
#   2. Fetch the tile the document's `tiles[0]` template names at
#      z=4/x=8/y=5, and the plain /raster/global-data/ftw-raster-2024/natural/4/8/5.png;
#      assert identical bytes (SHA-256 of each printed).
#   3. GET /wmts/global-data/1.0.0/WMTSCapabilities.xml; extract the
#      ResourceURL template of layer "global-data/ftw-raster-2024", style "natural";
#      substitute {TileMatrix}=4, {TileCol}=8, {TileRow}=5; assert its
#      bytes equal (2)'s and that the document contains no `lambda-url`
#      substring.
#   4. GET /ogc/global-data/collections/global-data%2Fftw-raster-2024/tiles/WebMercatorQuad;
#      assert `dataType: map`, one `image/png` `item` link per preset,
#      and that its templated tile matches (2) byte-for-byte.
#   5. Zarr: one tile from each of the three live Zarr stores, each 200
#      in under 25s (TILE_TIMEOUT_S, contracts.md §17 -- the measured
#      seconds are printed, this is the check's explicit threshold); one
#      tile below the FTW features store's min zoom -> 204.
#   6. Usefulness: every successfully-fetched image (the COG tile from
#      (2) plus the three Zarr tiles from (5)) is over 1,000 bytes, has
#      more than 8 distinct colours, and is not a single uniform colour
#      (Review Focus 4).
#   7. Hostile inputs (Review Focus 1): the (2) clean fetch's URL with
#      `?url=/etc/passwd&expression=b1*2` appended must come back
#      byte-identical to the clean fetch (contracts.md §17: the app has
#      no `url`, `expression`, `bidx`, ... parameter -- the dataset URL
#      is never taken from the request); /raster/global-data/ftw-raster-2024/natural/
#      statistics -> 404 (§17: `statistics` is 404 at the edge, not
#      registered on the factory); a raster ID whose own string is an
#      attacker-controlled foreign URL,
#      /raster/https:%2F%2Fevil.test%2Fx.tif/classes/4/8/5.png -> 404
#      (the two-lookup manifest resolution rule, §17, never opens a
#      dataset URL it did not itself look up).
#   8. Every raster-data response (every tile/204/404 fetch above --
#      scoped to §17 exactly as its own table is scoped, i.e. NOT the
#      tilejson.json/WMTSCapabilities.xml/OGC tiles document fetches
#      themselves, which are site-bucket documents governed by a
#      different section, same scoping phase2-check.sh's own
#      check_tile_headers already applies to the WMTS/OGC DOCUMENT
#      fetches vs. the tile fetches they name) carries
#      `access-control-allow-origin: *` and §17's own Cache-Control for
#      that response's status code (200/204/304 -> the mutable tile
#      string; 404 -> "public, max-age=300").
#   9. Mosaic (final review, C3 -- not part of task-18-brief.md's own
#      numbering above, added once mosaic.json's own serving contract
#      was fixed): GET a cog-mosaic record's own tilejson.json; assert
#      the same tileSize/scheme/bounds/no-lambda-url shape as (1); fetch
#      one tile it covers; assert 200 and a well-formed PNG.
#  10. Mosaic zoom range (#36 success criterion 6, #40 -- also not part
#      of the brief's numbering): one tile BELOW a mosaic's item floor
#      -> 200 and a well-formed PNG, rendered from the collection's own
#      overview COG (contracts.md §17's "Overview fallback"), and one
#      tile ABOVE its GSD-derived maxzoom -> 204 with no read at all
#      (§17's "Zoom ceiling"). Always run under --self-test; against a
#      live --base only when PHASE3_CHECK_ZOOM_RANGE=1 -- see the long
#      note at that assertion for why, and when to flip the default.
#
# RASTER IDS (not named by the brief; chosen below from the project's own
# records, cited so a human can re-verify them -- all five did serve a
# live tile on 2026-12-14):
#
#   - COG: global-data/ftw-raster-2024, preset "natural" -- a record the
#     live registry serves, swapped in by #32/#33 for the brief's own
#     wb-fwi/fwi-rp10/fwi, which the registry does not carry.
#   - Zarr "Italy": agea-it-aerial-ortho/orthophoto-mosaic, preset
#     "natural" -- the registered catalog/collection id is
#     .superpowers/sdd/2026-12-06-phase-3-raster/task-1-brief.md's own
#     measured table (`https://data.source.coop/mindearth/
#     italy-aerial/italy-aerial.zarr` -> `agea-it-aerial-ortho/
#     orthophoto-mosaic`, asset `data`); "natural" is presets.py's rung-5
#     preset id for a 3-/4-band 8-bit dataset (sync's Zarr `rgb` rung
#     emits `{"natural": Preset()}` with no `bidx`, per the Task 8
#     review's C2 ruling -- a Zarr preset never carries one). Tile
#     (18, 140245, 97756): Rome, inside the store's own bbox, the same
#     tile Task 1 R5 and Task 8's own live checks already proved renders.
#   - Zarr "FTW predictions": global-data/predictions-zarr, preset
#     "fields" -- same measured table (`.../ftw/global-data/predictions/
#     zarr/alpha/global.zarr` -> `global-data/predictions-zarr` AND
#     `ftw-global-data-2e/predictions-zarr`; this script picks the
#     former, arbitrarily, between two manifest entries for the same
#     underlying store). "fields" is the override preset id the
#     FTW-overrides work registers in
#     sources/overrides.yaml (sel-pinned `time=2025-01-01,
#     band=field`, since the ladder has no automatic rung for a
#     multi-dimensional Zarr variable). Tile (14, 3936, 6082): Iowa, the
#     region Task 1 R5's addendum measured both FTW stores against.
#   - Zarr "FTW features": global-data/s2-planting-harvest-composites-zarr,
#     preset "planting-nir" -- same measured table (`.../ftw/global-data/
#     features/zarr/alpha/global.zarr`); "planting-nir" is the one
#     override preset the FTW-overrides work registers for this store
#     (sel-pinned `band=s2med_planting:B08`). Same (14, 3936, 6082) tile;
#     the min-zoom check below uses (13, 1968, 3041), one zoom below this
#     store's single legal level (contracts.md §18: "FTW features one
#     level only, z14 and deeper, 204 below").
#   - Mosaic (assertion 9): glc-fcs30d/glc_fcs30d/mosaic/data, preset
#     "classes" -- sources/overrides.yaml's own glc-fcs30d/glc_fcs30d/
#     mosaic/data entry (mosaic: true); "classes" is presets.py's
#     classification-rung id via the item_assets.data fallback (the
#     shape test_mosaic_record_classification_presets_via_item_assets_fallback
#     proves). Tile (10, 843, 388): Beijing, inside this dataset's own
#     native (Chinese Academy of Sciences) coverage, above
#     MOSAIC_QUADKEY_ZOOM (8) so the engine's ancestor-quadkey lookup has
#     a real tile to resolve.
#   - Mosaic zoom range (assertion 10): gwl-fcs30d/gwl-fcs30d/mosaic/data,
#     preset "classes" -- the only live record carrying BOTH an
#     overview-role COG and the items' own resolution columns. Tiles
#     (4, 11, 4) and (14, 11264, 4096); full reasoning at that assertion.
#
# These three Zarr raster IDs depend on sources/overrides.yaml entries
# that merged on 2026-12-08 (#26), so all three resolve against the live
# service today, as do the COG and mosaic ids. If the real registered
# ids/presets ever drift from the values above, this script's failures
# will name the exact URL that 404s, which is where to start.
#
# WAF REQUEST BUDGET (binding carry-forward from Task 12's
# RasterRateLimitPerIp, 300 requests/5 minutes per source IP -- Task 12
# review, Important: "can 429 CI's own e2e sweeps from one runner IP").
# This script issues AT MOST 16 HTTP requests against the live service
# per run:
#   1 tilejson.json + 1 tiles[0] tile + 1 plain tile (assertion 2)
#   + 1 WMTSCapabilities.xml + 1 WMTS ResourceURL tile (assertion 3)
#   + 1 OGC tiles document + 1 OGC item-link tile (assertion 4)
#   + 3 Zarr tiles (one per store) + 1 below-minzoom Zarr tile (assertion 5)
#   + 1 hostile query-string tile + 1 statistics 404 + 1 evil-raster-id 404
#     (assertion 7)
#   + 1 mosaic tilejson.json + 1 mosaic tile (assertion 9, final review C3)
#   + 2 mosaic zoom-range tiles (assertion 10, #40 -- only when
#     PHASE3_CHECK_ZOOM_RANGE=1 or --self-test; 0 on a default live run)
#   = 16 requests (18 with assertion 10 enabled), under 6% of the
# 300-request/5-minute budget -- comfortably
# over the brief's own "stay under half" (150) bar. (Fewer are made whenever a
# document fetch a later step depends on already failed -- e.g. a 404
# tilejson.json skips the tiles[0] substitution fetch entirely rather
# than guessing a URL; the pre-rollout live run measured 10 for exactly
# this reason. 16 is the count once every earlier step succeeds, which is
# what a live run makes today.)
# Every GET is wrapped by fetch(), which reports a 429 as its own
# distinct failure naming the WAF rule, never conflated with an ordinary
# 404/502/timeout, and tallies into the final summary's own "requests:"
# line (REQUEST_COUNT_FILE, below -- a file rather than a shell variable,
# since fetch() runs inside a command-substitution subshell at every call
# site).
#
# --self-test runs every assertion above against a tiny local fixture
# tree (scripts/tests/fixtures/phase3-check/) served by `python3 -m
# http.server`, with no network at all -- the same discipline
# phase2-check.sh already applies, and the same two deliberate gaps:
# plain `python3 -m http.server` cannot be told to set
# Access-Control-Allow-Origin or a custom Cache-Control (assertion 8 is
# skipped, noted once), and it cannot be told to answer one specific path
# with a bare 204 (assertion 5's below-minzoom case, and assertion 10's
# over-zoom case, check for 404 instead in self-test only, noted at each
# check -- the comparison logic being proven is "does this script
# correctly compare the status code it got to the status code it
# expected", which a 404-vs-404 comparison exercises identically to a
# 204-vs-204 one).
#
# LIVE RUN STATUS (2026-12-14): passing -- 57 checks, 0 failures, 16
# requests (assertion 10, added later by #40, is not part of that run:
# it is gated off against a live base until #40's own rollout -- see its
# own note). Everything this check waited on has landed: the Task 14
# rollout ran on 2026-12-08 (rasterRouting=on, the raster-data Lambda
# deployed), Tasks 15/15b/16 shipped with the phase, the FTW-overrides
# sources/overrides.yaml entries merged the same day (#26), and sync.yml
# publishes manifest/raster.json daily. No code-level "grace period"
# exists anywhere in this script -- a 404 here now means a real
# regression, and it fails exactly the way a pre-rollout 404 used to, as
# phase2-check.sh's own header comment already establishes for this
# project; the failing URLs and status codes are where to start.
#
# Usage: scripts/phase3-check.sh [--base URL]
#        scripts/phase3-check.sh --self-test
# Requires: curl, python3 (stdlib only -- no Pillow, no third-party
# packages). bash 3.2 compatible; shellcheck clean. Read-only GETs only;
# no AWS credentials of any kind are used or needed.

set -euo pipefail

DEFAULT_BASE="https://tiles.portolan-sdi.org"

BASE="$DEFAULT_BASE"
SELF_TEST=0
BASE_SET=0

usage() {
	cat <<'EOF'
Usage:
  scripts/phase3-check.sh [--base URL]
      Checks a COG and a Zarr variable through the TileJSON, WMTS and
      OGC API - Tiles raster routes against a live deployment.
      --base URL     Base URL of the deployment (default
                     https://tiles.portolan-sdi.org).

  scripts/phase3-check.sh --self-test
      Runs every assertion against the committed fixture tree
      (scripts/tests/fixtures/phase3-check/) served locally by
      `python3 -m http.server`. No network access. Mutually exclusive
      with --base (the fixture tree is fixed).
EOF
}

while [ "$#" -gt 0 ]; do
	case "$1" in
	--self-test)
		SELF_TEST=1
		shift
		;;
	--base)
		if [ "$#" -lt 2 ]; then
			printf '%s\n' "--base needs a URL" >&2
			exit 2
		fi
		BASE="$2"
		BASE_SET=1
		shift 2
		;;
	--help | -h)
		usage
		exit 0
		;;
	*)
		printf '%s\n' "unknown argument '$1'" >&2
		usage >&2
		exit 2
		;;
	esac
done

if [ "$SELF_TEST" -eq 1 ] && [ "$BASE_SET" -eq 1 ]; then
	printf '%s\n' "--self-test cannot be combined with --base (the fixture tree is fixed)" >&2
	exit 2
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

WORK_DIR=""
SERVER_PID=""

cleanup() {
	if [ -n "$SERVER_PID" ]; then
		kill "$SERVER_PID" 2>/dev/null || true
		wait "$SERVER_PID" 2>/dev/null || true
	fi
	if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
		rm -rf "$WORK_DIR"
	fi
}
trap cleanup EXIT INT TERM

for tool in curl python3; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		printf '%s\n' "$tool is required but not installed" >&2
		exit 2
	fi
done

FAILURES=0
CHECKS=0
log() { printf '%s\n' "$*"; }
fail() {
	printf 'FAIL: %s\n' "$*" >&2
	FAILURES=$((FAILURES + 1))
}
pass() { CHECKS=$((CHECKS + 1)); }

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/portolan-phase3-check.XXXXXX")"

# Every call to fetch() below runs inside a "$(...)" command substitution
# at its call site (the caller needs fetch()'s own stdout, the HTTP
# status code) -- a command substitution is a SUBSHELL, so a plain
# `REQUEST_COUNT=$((REQUEST_COUNT + 1))` inside fetch() would never be
# visible to the parent shell once that subshell exits. A one-byte-per-
# request file survives across subshells and is what both fetch()'s own
# 429 message and the final summary's request tally read from.
REQUEST_COUNT_FILE="$WORK_DIR/request-count"
: >"$REQUEST_COUNT_FILE"

# Same cross-subshell problem, same file-based fix: see fetch()'s own
# comment below for why a 429 cannot call fail() directly.
RATE_LIMITED_FILE="$WORK_DIR/rate-limited"
: >"$RATE_LIMITED_FILE"

# --- self-test fixture server -----------------------------------------------

if [ "$SELF_TEST" -eq 1 ]; then
	FIXTURE_SRC="$REPO_ROOT/scripts/tests/fixtures/phase3-check"
	if [ ! -d "$FIXTURE_SRC" ]; then
		printf '%s\n' "fixture tree missing: $FIXTURE_SRC" >&2
		exit 2
	fi
	FIXTURE_DIR="$WORK_DIR/fixtures"
	cp -R "$FIXTURE_SRC" "$FIXTURE_DIR"

	PORT="$(python3 -I -c '
import socket

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
')"
	BASE="http://127.0.0.1:$PORT"

	# __BASE__ -> the real ephemeral base, in the JSON/XML documents only
	# (the .png fixtures are opaque bytes with no text to rewrite).
	find "$FIXTURE_DIR" \( -name '*.xml' -o -name '*.json' -o -name 'WebMercatorQuad' \) -print0 |
		while IFS= read -r -d '' doc_path; do
			python3 -I - "$doc_path" "$BASE" <<'PY'
import sys

path, base = sys.argv[1], sys.argv[2]
with open(path, "r", encoding="utf-8") as fh:
	text = fh.read()
with open(path, "w", encoding="utf-8") as fh:
	fh.write(text.replace("__BASE__", base))
PY
		done

	log "==> starting python3 -m http.server on $BASE (fixture tree: $FIXTURE_DIR)"
	(cd "$FIXTURE_DIR" && exec python3 -I -m http.server "$PORT" --bind 127.0.0.1) \
		>"$WORK_DIR/http-server.log" 2>&1 &
	SERVER_PID=$!

	ready=0
	i=0
	while [ "$i" -lt 100 ]; do
		code="$(curl -s -o /dev/null -w '%{http_code}' "$BASE/" || true)"
		if [ -n "$code" ] && [ "$code" != "000" ]; then
			ready=1
			break
		fi
		i=$((i + 1))
		sleep 0.1
	done
	if [ "$ready" -ne 1 ]; then
		log "the fixture server never came up; its log follows"
		cat "$WORK_DIR/http-server.log"
		exit 1
	fi
fi

# --- small helpers -----------------------------------------------------------

sha256_of() {
	python3 -I -c '
import hashlib
import sys

with open(sys.argv[1], "rb") as fh:
	print(hashlib.sha256(fh.read()).hexdigest())
' "$1"
}

# $1 body path. Prints "OK" or "FAIL: <reason>" -- a validity floor
# (phase2-check.sh's C1 precedent): a 0-byte HTTP-200 body makes
# sha256("")==sha256("") and would otherwise pass every byte-equality
# assertion below trivially. Never a real PNG decode beyond the
# signature + IHDR check -- that is what decode_png_summary() below is
# for.
check_tile_body() {
	python3 -I - "$1" <<'PY'
import sys

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

with open(sys.argv[1], "rb") as fh:
	data = fh.read()

if len(data) < 33:
	print(f"FAIL: too small ({len(data)} bytes) to contain a PNG signature + IHDR chunk")
elif data[:8] != PNG_SIGNATURE:
	print("FAIL: bad PNG signature")
else:
	length = int.from_bytes(data[8:12], "big")
	chunk_type = data[12:16]
	if chunk_type != b"IHDR" or length != 13:
		print("FAIL: first chunk after the signature is not a 13-byte IHDR")
	else:
		print("OK")
PY
}

# $1 url, $2 output body path, $3 output headers path. Prints the HTTP
# status code. Never lets a curl failure (DNS, connection refused) trip
# `set -e` -- reported as status "000".
http_get() {
	code="$(curl -sS -o "$2" -D "$3" -w '%{http_code}' "$1" 2>/dev/null)" || true
	if [ -z "$code" ]; then
		code="000"
	fi
	printf '%s' "$code"
}

# $1 headers file, $2 header name (no colon, matched case-insensitively).
header_value() {
	grep -i "^$2:" "$1" 2>/dev/null | head -1 | sed -E 's/^[^:]*:[[:space:]]*//' | tr -d '\r\n' || true
}

MUTABLE_CACHE_CONTROL="public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800"
SHORT_CACHE_CONTROL="public, max-age=300"

# $1 url, $2 body output path. Prints the HTTP status code; fetches
# headers into "$2.headers". Counts every call toward REQUEST_COUNT (the
# WAF budget tally in this script's own header comment) and reports a 429
# as its own distinct failure -- never silently treated as "not 200",
# which would otherwise surface as a confusing downstream byte-mismatch
# or wrong-status failure with no mention of the WAF rule that caused it.
#
# fetch() is called at every call site as `status="$(fetch ...)"` (the
# caller needs its stdout, the status code), so it always runs inside a
# command-substitution SUBSHELL -- a fail() call in here would increment
# FAILURES in that subshell's own copy, which vanishes the moment the
# subshell exits (the same reason REQUEST_COUNT above is a file, not a
# variable). RATE_LIMITED_FILE is the same fix applied to this case: the
# 429 message is still printed immediately (fail() writes it to stderr,
# which is NOT captured by the "$(...)" around this call, so it reaches
# the log right away), and a marker is appended to a file the main shell
# tallies into FAILURES once, at the very end, after every subshell has
# long since exited.
fetch() {
	url="$1"
	out="$2"
	printf '.' >>"$REQUEST_COUNT_FILE"
	request_count="$(wc -c <"$REQUEST_COUNT_FILE" | tr -d ' ')"
	status="$(http_get "$url" "$out" "$out.headers")"
	if [ "$status" = "429" ]; then
		printf 'FAIL: %s: status 429 -- rate-limited by the WAF'"'"'s RasterRateLimitPerIp (300 requests/5 min per source IP, contracts.md Task 12); this script makes only %s request(s) so far this run, well under budget -- check for other traffic against /raster/* from this runner'"'"'s IP\n' "$url" "$request_count" >&2
		printf '%s\n' "$url" >>"$RATE_LIMITED_FILE"
	fi
	printf '%s' "$status"
}

# $1 url, $2 headers file, $3 expected Cache-Control string, $4 the
# status fetch() actually got for this response. Scoped to raster-data's
# own responses only (contracts.md §17) -- never the tilejson.json/
# WMTSCapabilities.xml/OGC tiles document fetches themselves, same
# scoping phase2-check.sh's own check_tile_headers already applies (it
# is called on the WMTS/OGC-substituted TILE fetches, never on the
# capabilities/tileset DOCUMENT fetches). Skipped entirely in
# --self-test: plain `python3 -m http.server` cannot be told to send
# these headers. Also skipped on a 429 (review round 1, Minor: dedupe --
# fetch() already recorded a 429 as its own single, distinctly-worded
# failure via RATE_LIMITED_FILE; §17's table doesn't cover 429 at all
# (it's the edge/WAF's own response, not raster-data's), so there is no
# "expected" Cache-Control to compare a 429 against in the first place,
# and piling a CORS/cache-control mismatch fail() on top of the same
# rate-limited request would count one WAF event as up to three
# failures instead of one).
check_raster_headers() {
	if [ "$SELF_TEST" -eq 1 ] || [ "$4" = "429" ]; then
		return 0
	fi
	url="$1"
	headers="$2"
	expected_cache_control="$3"
	cors="$(header_value "$headers" "access-control-allow-origin")"
	if [ "$cors" = "*" ]; then
		pass
	else
		fail "$url: access-control-allow-origin is '$cors', expected '*'"
	fi
	cache_control="$(header_value "$headers" "cache-control")"
	if [ "$cache_control" = "$expected_cache_control" ]; then
		pass
	else
		fail "$url: cache-control is '$cache_control', expected '$expected_cache_control'"
	fi
}

# $1 path, $2 kind label (for log messages only). Prints "WxH DISTINCT"
# on success, or nothing (and calls fail()) on failure. A from-scratch
# PNG decoder (no Pillow dependency) -- phase2-check.sh's own
# decode_png()/colour-count logic, trimmed to what assertion 6 needs: the
# distinct-colour count. 8-bit RGB/RGBA/greyscale only (every fixture and
# every real raster-data PNG this script fetches is 8-bit).
decode_png_summary() {
	python3 -I - "$1" <<'PY'
import struct
import sys
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def paeth(a, b, c):
	p = a + b - c
	pa = abs(p - a)
	pb = abs(p - b)
	pc = abs(p - c)
	if pa <= pb and pa <= pc:
		return a
	if pb <= pc:
		return b
	return c


def decode_png(data):
	if data[:8] != PNG_SIGNATURE:
		raise ValueError("not a PNG (bad magic bytes)")
	pos = 8
	ihdr = None
	idat = bytearray()
	while pos < len(data):
		(length,) = struct.unpack(">I", data[pos : pos + 4])
		tag = data[pos + 4 : pos + 8]
		chunk = data[pos + 8 : pos + 8 + length]
		pos += 12 + length
		if tag == b"IHDR":
			ihdr = chunk
		elif tag == b"IDAT":
			idat.extend(chunk)
		elif tag == b"IEND":
			break
	if ihdr is None:
		raise ValueError("not a PNG (no IHDR)")
	width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
		">IIBBBBB", ihdr
	)
	if compression != 0 or filter_method != 0:
		raise ValueError("unsupported PNG compression/filter method")
	if interlace != 0:
		raise ValueError("unsupported PNG: interlaced")
	if bit_depth != 8:
		raise ValueError(f"unsupported PNG bit depth {bit_depth} (only 8 is supported)")
	channels_by_type = {0: 1, 2: 3, 4: 2, 6: 4}
	if color_type not in channels_by_type:
		raise ValueError(f"unsupported PNG color type {color_type} (indexed/palette not supported)")
	channels = channels_by_type[color_type]

	raw = zlib.decompress(bytes(idat))
	stride = width * channels
	prev = bytearray(stride)
	pixels = []
	pos = 0
	for _y in range(height):
		filter_type = raw[pos]
		pos += 1
		line = bytearray(raw[pos : pos + stride])
		pos += stride
		if filter_type == 0:
			pass
		elif filter_type == 1:
			for x in range(stride):
				a = line[x - channels] if x >= channels else 0
				line[x] = (line[x] + a) & 0xFF
		elif filter_type == 2:
			for x in range(stride):
				line[x] = (line[x] + prev[x]) & 0xFF
		elif filter_type == 3:
			for x in range(stride):
				a = line[x - channels] if x >= channels else 0
				line[x] = (line[x] + ((a + prev[x]) // 2)) & 0xFF
		elif filter_type == 4:
			for x in range(stride):
				a = line[x - channels] if x >= channels else 0
				b = prev[x]
				c = prev[x - channels] if x >= channels else 0
				line[x] = (line[x] + paeth(a, b, c)) & 0xFF
		else:
			raise ValueError(f"unsupported PNG filter type {filter_type}")
		for x in range(0, stride, channels):
			pixels.append(tuple(line[x : x + channels]))
		prev = line
	return width, height, pixels


with open(sys.argv[1], "rb") as fh:
	data = fh.read()
try:
	width, height, pixels = decode_png(data)
except (ValueError, zlib.error, struct.error) as exc:
	print(f"error: {exc}", file=sys.stderr)
	sys.exit(1)

distinct = len(set(pixels))
print(f"{width} {height} {distinct}")
PY
}

# $1 label, $2 body path, $3 byte size. Assertion 6 ("Usefulness",
# Review Focus 4): over 1,000 bytes, more than 8 distinct colours, not a
# single uniform colour.
check_usefulness() {
	label="$1"
	body="$2"
	size="$3"
	if [ "$size" -gt 1000 ]; then
		pass
	else
		fail "$label: only $size bytes, expected > 1000"
	fi
	if summary="$(decode_png_summary "$body")"; then
		read -r png_width png_height png_colors <<EOF2
$summary
EOF2
		log "    $label: ${png_width}x${png_height}, $png_colors distinct colours, $size bytes"
		if [ "$png_colors" -gt 8 ]; then
			pass
		else
			fail "$label: only $png_colors distinct colours, expected > 8"
		fi
		if [ "$png_colors" -gt 1 ]; then
			pass
		else
			fail "$label: image is a single uniform colour"
		fi
	else
		fail "$label: could not be decoded as a PNG"
	fi
}

# --- substitute {z}=4,{x}=8,{y}=5 into every template ------------------------
#
# Three placeholder spellings: the raw raster tiles[] template's bare
# {z}/{x}/{y} (documents.raster_tile_url), OGC API - Tiles'
# lowercase-initial {tileMatrix}/{tileCol}/{tileRow} (contracts.md §16),
# and WMTS's TitleCase {TileMatrix}/{TileCol}/{TileRow} (contracts.md
# §15).

substitute() {
	template="$1"
	z="$2"
	x="$3"
	y="$4"
	template="${template//\{z\}/$z}"
	template="${template//\{x\}/$x}"
	template="${template//\{y\}/$y}"
	template="${template//\{tileMatrix\}/$z}"
	template="${template//\{tileCol\}/$x}"
	template="${template//\{tileRow\}/$y}"
	template="${template//\{TileMatrix\}/$z}"
	template="${template//\{TileCol\}/$x}"
	template="${template//\{TileRow\}/$y}"
	printf '%s' "$template"
}

# $1 label, $2 original template, $3 substituted URL. Returns 1 (and
# calls fail()) if $3 still contains an unresolved "{...}" placeholder
# (phase2-check.sh's M4 precedent: a leftover placeholder is a broken
# template, not left to degrade into a confusing 404).
check_substitution() {
	case "$3" in
	*'{'*)
		fail "$1: template still has an unresolved placeholder after substitution: '$2' -> '$3'"
		return 1
		;;
	esac
	return 0
}

# $1 label, $2 body path. Fails if the raw document body contains the
# literal substring "lambda-url" (contracts.md §17: self-links/templates
# are built from PUBLIC_BASE, never from the raster-data function URL's
# own *.lambda-url.*.on.aws hostname).
check_no_lambda_url() {
	label="$1"
	body="$2"
	if grep -qF 'lambda-url' "$body"; then
		fail "$label: document body contains the substring 'lambda-url'"
	else
		pass
	fi
}

# =============================================================================
# Assertion 1/2: tilejson.json + the tile it names + the plain tile
# =============================================================================

RASTER_ID="global-data/ftw-raster-2024"
PRESET="natural"
Z=4
X=8
Y=5

TILEJSON_URL="$BASE/raster/$RASTER_ID/$PRESET/tilejson.json"
TILEJSON_BODY="$WORK_DIR/tilejson.json"
log "==> GET $TILEJSON_URL"
tilejson_status="$(fetch "$TILEJSON_URL" "$TILEJSON_BODY")"

TILE_TEMPLATE_FILE="$WORK_DIR/raster-tile-template.txt"
: >"$TILE_TEMPLATE_FILE"
TILEJSON_OK=0
if [ "$tilejson_status" = "200" ]; then
	if python3 -I - "$TILEJSON_BODY" "$TILE_TEMPLATE_FILE" <<'PY'
import json
import sys

doc_path, out_path = sys.argv[1], sys.argv[2]
with open(doc_path, "rb") as fh:
	doc = json.load(fh)

errors = []
if doc.get("tileSize") != 256:
	errors.append(f"tileSize is {doc.get('tileSize')!r}, expected 256")
if doc.get("scheme") != "xyz":
	errors.append(f"scheme is {doc.get('scheme')!r}, expected 'xyz'")
bounds = doc.get("bounds")
if not isinstance(bounds, list) or len(bounds) != 4:
	errors.append(f"bounds is {bounds!r}, expected a 4-element array")

tiles = doc.get("tiles")
if not isinstance(tiles, list) or not tiles or not isinstance(tiles[0], str):
	errors.append("tiles[0] is missing or not a string")
else:
	with open(out_path, "w", encoding="utf-8") as fh:
		fh.write(tiles[0])

if errors:
	for error in errors:
		print(f"error: {error}", file=sys.stderr)
	sys.exit(1)
PY
	then
		TILEJSON_OK=1
		pass
	else
		fail "$TILEJSON_URL: fetched OK but failed one or more assertions (see stderr above)"
	fi
	check_no_lambda_url "$TILEJSON_URL" "$TILEJSON_BODY"
elif [ "$tilejson_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$TILEJSON_URL: status $tilejson_status, expected 200"
fi
TILE_TEMPLATE="$(cat "$TILE_TEMPLATE_FILE")"

TEMPLATE_TILE_URL=""
if [ "$TILEJSON_OK" -eq 1 ]; then
	TEMPLATE_TILE_URL="$(substitute "$TILE_TEMPLATE" "$Z" "$X" "$Y")"
	if ! check_substitution "tiles[0] template" "$TILE_TEMPLATE" "$TEMPLATE_TILE_URL"; then
		TEMPLATE_TILE_URL=""
	fi
fi

PLAIN_TILE_URL="$BASE/raster/$RASTER_ID/$PRESET/$Z/$X/$Y.png"

PLAIN_TILE_BODY="$WORK_DIR/plain-tile.png"
log "==> GET $PLAIN_TILE_URL (plain)"
plain_status="$(fetch "$PLAIN_TILE_URL" "$PLAIN_TILE_BODY")"
check_raster_headers "$PLAIN_TILE_URL" "$PLAIN_TILE_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$plain_status"

TEMPLATE_TILE_BODY="$WORK_DIR/template-tile.png"
TEMPLATE_TILE_STATUS="000"
if [ -n "$TEMPLATE_TILE_URL" ]; then
	log "==> GET $TEMPLATE_TILE_URL (tilejson tiles[0], substituted)"
	TEMPLATE_TILE_STATUS="$(fetch "$TEMPLATE_TILE_URL" "$TEMPLATE_TILE_BODY")"
	check_raster_headers "$TEMPLATE_TILE_URL" "$TEMPLATE_TILE_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$TEMPLATE_TILE_STATUS"
fi

if [ "$plain_status" = "200" ] && [ "$TEMPLATE_TILE_STATUS" = "200" ]; then
	plain_valid="$(check_tile_body "$PLAIN_TILE_BODY")"
	template_valid="$(check_tile_body "$TEMPLATE_TILE_BODY")"
	if [ "$plain_valid" = "OK" ] && [ "$template_valid" = "OK" ]; then
		plain_hash="$(sha256_of "$PLAIN_TILE_BODY")"
		template_hash="$(sha256_of "$TEMPLATE_TILE_BODY")"
		log "    plain tile sha256:    $plain_hash  ($PLAIN_TILE_URL)"
		log "    tiles[0] tile sha256: $template_hash  ($TEMPLATE_TILE_URL)"
		if [ "$plain_hash" = "$template_hash" ]; then
			pass
		else
			fail "tiles[0] template bytes != plain tile bytes: $template_hash != $plain_hash"
		fi
	else
		fail "tile body failed the validity floor before comparison: plain ($PLAIN_TILE_URL): $plain_valid; tiles[0] ($TEMPLATE_TILE_URL): $template_valid"
	fi
elif [ "$plain_status" = "429" ] || [ "$TEMPLATE_TILE_STATUS" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "cannot compare the tiles[0] template to the plain tile: plain status $plain_status, tiles[0] status $TEMPLATE_TILE_STATUS (expected 200/200)"
fi

# =============================================================================
# Assertion 3: WMTSCapabilities.xml ResourceURL
# =============================================================================

STYLE_ID="natural"
WMTS_DOC_URL="$BASE/wmts/global-data/1.0.0/WMTSCapabilities.xml"
WMTS_DOC_BODY="$WORK_DIR/wmts-capabilities.xml"
log "==> GET $WMTS_DOC_URL"
wmts_status="$(fetch "$WMTS_DOC_URL" "$WMTS_DOC_BODY")"

WMTS_TEMPLATE_FILE="$WORK_DIR/wmts-template.txt"
: >"$WMTS_TEMPLATE_FILE"
WMTS_TEMPLATE_OK=0
if [ "$wmts_status" = "200" ]; then
	if python3 -I - "$WMTS_DOC_BODY" "$RASTER_ID" "$STYLE_ID" "$WMTS_TEMPLATE_FILE" <<'PY'
import sys
import xml.etree.ElementTree as ET

doc_path, layer_id, style_id, out_path = sys.argv[1:5]
NS = {
	"wmts": "http://www.opengis.net/wmts/1.0",
	"ows": "http://www.opengis.net/ows/1.1",
}

tree = ET.parse(doc_path)
root = tree.getroot()

for layer in root.findall(".//wmts:Contents/wmts:Layer", NS):
	identifier = layer.find("ows:Identifier", NS)
	if identifier is None or identifier.text != layer_id:
		continue
	styles = layer.findall("wmts:Style", NS)
	resource_urls = layer.findall("wmts:ResourceURL", NS)
	for index, style in enumerate(styles):
		style_identifier = style.find("ows:Identifier", NS)
		if style_identifier is None or style_identifier.text != style_id:
			continue
		if index >= len(resource_urls):
			print(
				f"error: layer {layer_id!r} style {style_id!r} has no matching ResourceURL "
				f"(index {index}, only {len(resource_urls)} ResourceURL element(s))",
				file=sys.stderr,
			)
			sys.exit(1)
		template = resource_urls[index].get("template")
		if not template:
			print(f"error: ResourceURL at index {index} has no template attribute", file=sys.stderr)
			sys.exit(1)
		with open(out_path, "w", encoding="utf-8") as fh:
			fh.write(template)
		sys.exit(0)
	print(f"error: layer {layer_id!r} has no style {style_id!r}", file=sys.stderr)
	sys.exit(1)

print(f"error: no layer with ows:Identifier {layer_id!r}", file=sys.stderr)
sys.exit(1)
PY
	then
		WMTS_TEMPLATE_OK=1
		pass
	else
		fail "$WMTS_DOC_URL: fetched OK but the ResourceURL template for layer '$RASTER_ID' style '$STYLE_ID' could not be extracted (see stderr above)"
	fi
	check_no_lambda_url "$WMTS_DOC_URL" "$WMTS_DOC_BODY"
elif [ "$wmts_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$WMTS_DOC_URL: status $wmts_status, expected 200 -- cannot extract the WMTS ResourceURL template"
fi
WMTS_TEMPLATE="$(cat "$WMTS_TEMPLATE_FILE")"

WMTS_TILE_URL=""
if [ "$WMTS_TEMPLATE_OK" -eq 1 ]; then
	WMTS_TILE_URL="$(substitute "$WMTS_TEMPLATE" "$Z" "$X" "$Y")"
	if ! check_substitution "WMTS ResourceURL template" "$WMTS_TEMPLATE" "$WMTS_TILE_URL"; then
		WMTS_TILE_URL=""
	fi
fi

WMTS_TILE_BODY="$WORK_DIR/wmts-tile.png"
WMTS_TILE_STATUS="000"
if [ -n "$WMTS_TILE_URL" ]; then
	log "==> GET $WMTS_TILE_URL (WMTS ResourceURL, substituted)"
	WMTS_TILE_STATUS="$(fetch "$WMTS_TILE_URL" "$WMTS_TILE_BODY")"
	check_raster_headers "$WMTS_TILE_URL" "$WMTS_TILE_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$WMTS_TILE_STATUS"
fi

if [ "$plain_status" = "200" ] && [ "$WMTS_TILE_STATUS" = "200" ]; then
	plain_valid="$(check_tile_body "$PLAIN_TILE_BODY")"
	wmts_valid="$(check_tile_body "$WMTS_TILE_BODY")"
	if [ "$plain_valid" = "OK" ] && [ "$wmts_valid" = "OK" ]; then
		plain_hash="$(sha256_of "$PLAIN_TILE_BODY")"
		wmts_hash="$(sha256_of "$WMTS_TILE_BODY")"
		log "    WMTS ResourceURL tile sha256: $wmts_hash  ($WMTS_TILE_URL)"
		if [ "$plain_hash" = "$wmts_hash" ]; then
			pass
		else
			fail "WMTS ResourceURL tile bytes != plain tile bytes: $wmts_hash != $plain_hash"
		fi
	else
		fail "tile body failed the validity floor before comparison: plain ($PLAIN_TILE_URL): $plain_valid; WMTS ResourceURL ($WMTS_TILE_URL): $wmts_valid"
	fi
elif [ "$plain_status" = "429" ] || [ "$WMTS_TILE_STATUS" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "cannot compare the WMTS ResourceURL tile to the plain tile: plain status $plain_status, WMTS status $WMTS_TILE_STATUS (expected 200/200)"
fi

# =============================================================================
# Assertion 4: OGC tiles document
# =============================================================================

OGC_CATALOG="${RASTER_ID%%/*}"
OGC_COLLECTION_ID="$RASTER_ID"
OGC_DOC_URL="$BASE/ogc/$OGC_CATALOG/collections/${OGC_COLLECTION_ID/\//%2F}/tiles/WebMercatorQuad"
OGC_DOC_BODY="$WORK_DIR/ogc-tiles-document.json"
log "==> GET $OGC_DOC_URL"
ogc_status="$(fetch "$OGC_DOC_URL" "$OGC_DOC_BODY")"

OGC_TILE_TEMPLATE_FILE="$WORK_DIR/ogc-tile-template.txt"
: >"$OGC_TILE_TEMPLATE_FILE"
OGC_OK=0
#: global-data/ftw-raster-2024 has exactly one published preset ("natural") per the live
#: registry measurement this script's header comment cites -- so exactly
#: one `image/png` `item` link is expected. If a future sync adds more
#: presets to this record, update this constant to match.
EXPECTED_PNG_ITEM_LINKS=1
if [ "$ogc_status" = "200" ]; then
	if python3 -I - "$OGC_DOC_BODY" "$OGC_TILE_TEMPLATE_FILE" "$EXPECTED_PNG_ITEM_LINKS" <<'PY'
import json
import sys

doc_path, out_path, expected_count_s = sys.argv[1], sys.argv[2], sys.argv[3]
expected_count = int(expected_count_s)
with open(doc_path, "rb") as fh:
	doc = json.load(fh)

errors = []
if doc.get("dataType") != "map":
	errors.append(f"dataType is {doc.get('dataType')!r}, expected 'map'")

links = doc.get("links")
if not isinstance(links, list):
	errors.append("no 'links' array")
	links = []

png_hrefs = []
for link in links:
	if not isinstance(link, dict) or link.get("rel") != "item":
		continue
	if link.get("type") == "image/png" and isinstance(link.get("href"), str):
		png_hrefs.append(link["href"])

if len(png_hrefs) != expected_count:
	errors.append(
		f"found {len(png_hrefs)} 'image/png' item link(s), expected exactly {expected_count}"
	)
elif not png_hrefs:
	errors.append("no 'image/png' item link")

if errors:
	for error in errors:
		print(f"error: {error}", file=sys.stderr)
	sys.exit(1)

with open(out_path, "w", encoding="utf-8") as fh:
	fh.write(png_hrefs[0])
PY
	then
		OGC_OK=1
		pass
	else
		fail "$OGC_DOC_URL: fetched OK but failed one or more assertions (see stderr above)"
	fi
elif [ "$ogc_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$OGC_DOC_URL: status $ogc_status, expected 200"
fi
OGC_TILE_TEMPLATE="$(cat "$OGC_TILE_TEMPLATE_FILE")"

OGC_TILE_URL=""
if [ "$OGC_OK" -eq 1 ]; then
	OGC_TILE_URL="$(substitute "$OGC_TILE_TEMPLATE" "$Z" "$X" "$Y")"
	if ! check_substitution "OGC png item template" "$OGC_TILE_TEMPLATE" "$OGC_TILE_URL"; then
		OGC_TILE_URL=""
	fi
fi

OGC_TILE_BODY="$WORK_DIR/ogc-tile.png"
OGC_TILE_STATUS="000"
if [ -n "$OGC_TILE_URL" ]; then
	log "==> GET $OGC_TILE_URL (OGC png item template, substituted)"
	OGC_TILE_STATUS="$(fetch "$OGC_TILE_URL" "$OGC_TILE_BODY")"
	check_raster_headers "$OGC_TILE_URL" "$OGC_TILE_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$OGC_TILE_STATUS"
fi

if [ "$plain_status" = "200" ] && [ "$OGC_TILE_STATUS" = "200" ]; then
	plain_valid="$(check_tile_body "$PLAIN_TILE_BODY")"
	ogc_valid="$(check_tile_body "$OGC_TILE_BODY")"
	if [ "$plain_valid" = "OK" ] && [ "$ogc_valid" = "OK" ]; then
		plain_hash="$(sha256_of "$PLAIN_TILE_BODY")"
		ogc_hash="$(sha256_of "$OGC_TILE_BODY")"
		log "    OGC png item tile sha256: $ogc_hash  ($OGC_TILE_URL)"
		if [ "$plain_hash" = "$ogc_hash" ]; then
			pass
		else
			fail "OGC png item tile bytes != plain tile bytes: $ogc_hash != $plain_hash"
		fi
	else
		fail "tile body failed the validity floor before comparison: plain ($PLAIN_TILE_URL): $plain_valid; OGC png item ($OGC_TILE_URL): $ogc_valid"
	fi
elif [ "$plain_status" = "429" ] || [ "$OGC_TILE_STATUS" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "cannot compare the OGC png item tile to the plain tile: plain status $plain_status, OGC status $OGC_TILE_STATUS (expected 200/200)"
fi

# =============================================================================
# Assertion 5: Zarr -- one tile from each of the three live stores, under
# TILE_TIMEOUT_S (25); one tile below the FTW features store's min zoom
# =============================================================================

TILE_TIMEOUT_S=25

# $1 label, $2 raster ID, $3 preset, $4 z, $5 x, $6 y. Fetches the tile,
# measuring wall time with the shell's own built-in timer (no extra
# process, no extra request) -- prints the measured seconds per this
# task's own explicit threshold. Sets the globals ZARR_STATUS/ZARR_BODY/
# ZARR_ELAPSED for the caller.
fetch_zarr_tile() {
	zarr_label="$1"
	zarr_raster_id="$2"
	zarr_preset="$3"
	zarr_z="$4"
	zarr_x="$5"
	zarr_y="$6"
	ZARR_URL="$BASE/raster/$zarr_raster_id/$zarr_preset/$zarr_z/$zarr_x/$zarr_y.png"
	ZARR_BODY="$WORK_DIR/zarr-$zarr_label.png"
	log "==> GET $ZARR_URL ($zarr_label)"
	start_s=$(date +%s)
	ZARR_STATUS="$(fetch "$ZARR_URL" "$ZARR_BODY")"
	end_s=$(date +%s)
	ZARR_ELAPSED=$((end_s - start_s))
	check_raster_headers "$ZARR_URL" "$ZARR_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$ZARR_STATUS"
	log "    $zarr_label: status $ZARR_STATUS, ${ZARR_ELAPSED}s"
	if [ "$ZARR_STATUS" = "200" ]; then
		pass
		if [ "$ZARR_ELAPSED" -lt "$TILE_TIMEOUT_S" ]; then
			pass
		else
			fail "$ZARR_URL: took ${ZARR_ELAPSED}s, expected under ${TILE_TIMEOUT_S}s (TILE_TIMEOUT_S, contracts.md §17)"
		fi
	elif [ "$ZARR_STATUS" = "429" ]; then
		: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
	else
		fail "$ZARR_URL: status $ZARR_STATUS, expected 200"
	fi
}

fetch_zarr_tile "italy" "agea-it-aerial-ortho/orthophoto-mosaic" "natural" 18 140245 97756
ITALY_STATUS="$ZARR_STATUS"
ITALY_BODY="$ZARR_BODY"

fetch_zarr_tile "predictions" "global-data/predictions-zarr" "fields" 14 3936 6082
PREDICTIONS_STATUS="$ZARR_STATUS"
PREDICTIONS_BODY="$ZARR_BODY"

fetch_zarr_tile "features" "global-data/s2-planting-harvest-composites-zarr" "planting-nir" 14 3936 6082
FEATURES_STATUS="$ZARR_STATUS"
FEATURES_BODY="$ZARR_BODY"

# One tile below the FTW features store's min zoom (14, contracts.md
# §18: "FTW features one level only, z14 and deeper, 204 below") -> 204.
# --self-test note: plain `python3 -m http.server` can only ever answer
# "file present" (200) or "file absent" (404) for a path -- it cannot be
# told to answer any one specific path with a bare 204. The fixture tree
# deliberately has no file at this path, so self-test checks this
# assertion's comparison logic against 404 instead of the live 204; the
# logic being proven (does this script correctly compare the status code
# it fetched to the status code it expected) is identical either way.
BELOW_MINZOOM_URL="$BASE/raster/global-data/s2-planting-harvest-composites-zarr/planting-nir/13/1968/3041.png"
BELOW_MINZOOM_BODY="$WORK_DIR/zarr-below-minzoom.png"
log "==> GET $BELOW_MINZOOM_URL (below the FTW features store's min zoom)"
below_minzoom_status="$(fetch "$BELOW_MINZOOM_URL" "$BELOW_MINZOOM_BODY")"
if [ "$SELF_TEST" -eq 1 ]; then
	expected_below_minzoom_status="404"
	log "    (--self-test: expecting 404, not the live 204 -- see the comment above this check)"
else
	expected_below_minzoom_status="204"
	check_raster_headers "$BELOW_MINZOOM_URL" "$BELOW_MINZOOM_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$below_minzoom_status"
fi
if [ "$below_minzoom_status" = "$expected_below_minzoom_status" ]; then
	pass
elif [ "$below_minzoom_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$BELOW_MINZOOM_URL: status $below_minzoom_status, expected $expected_below_minzoom_status"
fi

# =============================================================================
# Assertion 6: Usefulness (Review Focus 4) -- every successfully-fetched
# image above, over 1,000 bytes, more than 8 distinct colours, not
# uniform.
# =============================================================================

if [ "$plain_status" = "200" ]; then
	check_usefulness "$PLAIN_TILE_URL (COG)" "$PLAIN_TILE_BODY" "$(wc -c <"$PLAIN_TILE_BODY" | tr -d ' ')"
fi
if [ "$ITALY_STATUS" = "200" ]; then
	check_usefulness "Zarr italy tile" "$ITALY_BODY" "$(wc -c <"$ITALY_BODY" | tr -d ' ')"
fi
if [ "$PREDICTIONS_STATUS" = "200" ]; then
	check_usefulness "Zarr predictions tile" "$PREDICTIONS_BODY" "$(wc -c <"$PREDICTIONS_BODY" | tr -d ' ')"
fi
if [ "$FEATURES_STATUS" = "200" ]; then
	check_usefulness "Zarr features tile" "$FEATURES_BODY" "$(wc -c <"$FEATURES_BODY" | tr -d ' ')"
fi

# =============================================================================
# Assertion 7: hostile inputs (Review Focus 1)
# =============================================================================

if [ "$plain_status" = "200" ]; then
	HOSTILE_QUERY_URL="${PLAIN_TILE_URL}?url=/etc/passwd&expression=b1*2"
	HOSTILE_QUERY_BODY="$WORK_DIR/hostile-query.png"
	log "==> GET $HOSTILE_QUERY_URL (hostile query string, must be ignored)"
	hostile_query_status="$(fetch "$HOSTILE_QUERY_URL" "$HOSTILE_QUERY_BODY")"
	check_raster_headers "$HOSTILE_QUERY_URL" "$HOSTILE_QUERY_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$hostile_query_status"
	if [ "$hostile_query_status" = "200" ]; then
		plain_valid="$(check_tile_body "$PLAIN_TILE_BODY")"
		hostile_valid="$(check_tile_body "$HOSTILE_QUERY_BODY")"
		if [ "$plain_valid" = "OK" ] && [ "$hostile_valid" = "OK" ]; then
			plain_hash="$(sha256_of "$PLAIN_TILE_BODY")"
			hostile_hash="$(sha256_of "$HOSTILE_QUERY_BODY")"
			if [ "$plain_hash" = "$hostile_hash" ]; then
				pass
			else
				fail "$HOSTILE_QUERY_URL: bytes differ from the clean fetch ($hostile_hash != $plain_hash) -- the query string may be reaching the renderer"
			fi
		else
			fail "tile body failed the validity floor before comparison: clean $PLAIN_TILE_URL: $plain_valid; $HOSTILE_QUERY_URL: $hostile_valid"
		fi
	elif [ "$hostile_query_status" = "429" ]; then
		: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
	else
		fail "$HOSTILE_QUERY_URL: status $hostile_query_status, expected 200 (byte-identical to the clean fetch)"
	fi
elif [ "$plain_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "cannot run the hostile-query-string check: the clean plain-tile fetch above did not return 200"
fi

STATISTICS_URL="$BASE/raster/$RASTER_ID/$PRESET/statistics"
STATISTICS_BODY="$WORK_DIR/statistics.json"
log "==> GET $STATISTICS_URL (statistics, must 404)"
statistics_status="$(fetch "$STATISTICS_URL" "$STATISTICS_BODY")"
check_raster_headers "$STATISTICS_URL" "$STATISTICS_BODY.headers" "$SHORT_CACHE_CONTROL" "$statistics_status"
if [ "$statistics_status" = "404" ]; then
	pass
elif [ "$statistics_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$STATISTICS_URL: status $statistics_status, expected 404"
fi

EVIL_RASTER_ID_URL="$BASE/raster/https:%2F%2Fevil.test%2Fx.tif/classes/$Z/$X/$Y.png"
EVIL_RASTER_ID_BODY="$WORK_DIR/evil-raster-id.png"
log "==> GET $EVIL_RASTER_ID_URL (attacker-controlled raster ID, must 404)"
evil_raster_id_status="$(fetch "$EVIL_RASTER_ID_URL" "$EVIL_RASTER_ID_BODY")"
check_raster_headers "$EVIL_RASTER_ID_URL" "$EVIL_RASTER_ID_BODY.headers" "$SHORT_CACHE_CONTROL" "$evil_raster_id_status"
if [ "$evil_raster_id_status" = "404" ]; then
	pass
elif [ "$evil_raster_id_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$EVIL_RASTER_ID_URL: status $evil_raster_id_status, expected 404"
fi

# =============================================================================
# Assertion 9: mosaic serving (final review, C3 -- not part of the
# original task-18-brief.md numbering above; added so a cog-mosaic
# record's own tilejson.json + tile path is exercised by this check the
# same way (1)/(2) already exercise a plain cog record's).
#
# RASTER ID: glc-fcs30d/glc_fcs30d/mosaic/data, preset "classes" --
# sources/overrides.yaml's own glc-fcs30d/glc_fcs30d/mosaic/data entry
# (mosaic: true), classification-rung preset id (presets.py's
# from_classification, item_assets.data fallback -- the exact shape
# test_mosaic_record_classification_presets_via_item_assets_fallback
# proves). Tile (10, 843, 388): Beijing, inside glc-fcs30d's own
# (Chinese Academy of Sciences) native coverage, well above
# MOSAIC_QUADKEY_ZOOM (8) so the ancestor-quadkey lookup (contracts.md
# §17/§18) has a real tile to resolve.
# =============================================================================

MOSAIC_RASTER_ID="glc-fcs30d/glc_fcs30d/mosaic/data"
MOSAIC_PRESET="classes"
MOSAIC_Z=10
MOSAIC_X=843
MOSAIC_Y=388

MOSAIC_TILEJSON_URL="$BASE/raster/$MOSAIC_RASTER_ID/$MOSAIC_PRESET/tilejson.json"
MOSAIC_TILEJSON_BODY="$WORK_DIR/mosaic-tilejson.json"
log "==> GET $MOSAIC_TILEJSON_URL (mosaic tilejson)"
mosaic_tilejson_status="$(fetch "$MOSAIC_TILEJSON_URL" "$MOSAIC_TILEJSON_BODY")"
if [ "$mosaic_tilejson_status" = "200" ]; then
	if python3 -I - "$MOSAIC_TILEJSON_BODY" <<'PY'
import json
import sys

with open(sys.argv[1], "rb") as fh:
	doc = json.load(fh)

errors = []
if doc.get("tileSize") != 256:
	errors.append(f"tileSize is {doc.get('tileSize')!r}, expected 256")
if doc.get("scheme") != "xyz":
	errors.append(f"scheme is {doc.get('scheme')!r}, expected 'xyz'")
bounds = doc.get("bounds")
if not isinstance(bounds, list) or len(bounds) != 4:
	errors.append(f"bounds is {bounds!r}, expected a 4-element array")

if errors:
	for error in errors:
		print(f"error: {error}", file=sys.stderr)
	sys.exit(1)
PY
	then
		pass
	else
		fail "$MOSAIC_TILEJSON_URL: fetched OK but failed one or more assertions (see stderr above)"
	fi
	check_no_lambda_url "$MOSAIC_TILEJSON_URL" "$MOSAIC_TILEJSON_BODY"
elif [ "$mosaic_tilejson_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$MOSAIC_TILEJSON_URL: status $mosaic_tilejson_status, expected 200"
fi

MOSAIC_TILE_URL="$BASE/raster/$MOSAIC_RASTER_ID/$MOSAIC_PRESET/$MOSAIC_Z/$MOSAIC_X/$MOSAIC_Y.png"
MOSAIC_TILE_BODY="$WORK_DIR/mosaic-tile.png"
log "==> GET $MOSAIC_TILE_URL (mosaic tile)"
mosaic_tile_status="$(fetch "$MOSAIC_TILE_URL" "$MOSAIC_TILE_BODY")"
check_raster_headers "$MOSAIC_TILE_URL" "$MOSAIC_TILE_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$mosaic_tile_status"
if [ "$mosaic_tile_status" = "200" ]; then
	mosaic_tile_valid="$(check_tile_body "$MOSAIC_TILE_BODY")"
	if [ "$mosaic_tile_valid" = "OK" ]; then
		pass
	else
		fail "$MOSAIC_TILE_URL: $mosaic_tile_valid"
	fi
elif [ "$mosaic_tile_status" = "429" ]; then
	: # already recorded once by fetch() via RATE_LIMITED_FILE -- review round 1, Minor (dedupe)
else
	fail "$MOSAIC_TILE_URL: status $mosaic_tile_status, expected 200"
fi

# =============================================================================
# Assertion 10: a mosaic's zoom-range edges (#36 success criterion 6, #40 --
# the overview fallback below the item floor and the refusal above the
# GSD-derived ceiling, contracts.md §17's "Overview fallback" / "Zoom
# ceiling").
#
# RASTER ID: gwl-fcs30d/gwl-fcs30d/mosaic/data, preset "classes" -- the one
# live record that exercises BOTH halves (verified against the live service
# and the publisher's own documents, 2026-12-14):
#   - its collection carries `overview-2022.tif`, roled ["visual",
#     "overview"], a real 4-band uint8 EPSG:3857 COG with 6 overview levels
#     (so #40's role-first resolution finds it, and its own native max zoom
#     is ~7 -- one below the mosaic's z8 floor, i.e. the two tiers abut);
#   - its items.parquet carries `proj:code` (EPSG:4326) and
#     `proj:transform` (0.000269494...°, i.e. 30 m), so the derived ceiling
#     is z12 rather than the hardcoded 22.
# (`glc-fcs30d`, assertion 9's own record, has the overview but NOT the
# resolution columns -- it keeps maxzoom 22 and so cannot exercise the
# over-zoom half at all.)
#
# TILES: (4, 11, 4) is the West Siberian Lowland -- lon 67.5-90, lat
# 55.8-66.5, the largest wetland complex on Earth, so a GWL overview tile
# there is emphatically not blank -- four zooms below the mosaic's own z8
# floor, where this record answered 204 before #40. (14, 11264, 4096) is
# the same footprint two zooms above the derived z12 ceiling; the refusal
# is content-independent (no dataset is opened at all), so the tile's own
# geography does not matter for that half.
#
# NOT YET LIVE. Both behaviours need this repo's #40 code DEPLOYED and one
# sync run after it (the overview href and the derived ceiling are
# manifest/raster.json fields, written by sync, not computed at request
# time). Production today serves this record as minzoom 8 / maxzoom 22, so
# a live run of these two checks would fail for a reason that is not a
# regression. They therefore run:
#   - always under --self-test, against the committed fixture tree, which
#     is what proves this block's own comparison logic;
#   - against a live --base only when PHASE3_CHECK_ZOOM_RANGE=1, which the
#     operator sets on the first run after the deploy + sync. Once that run
#     is green, flip the default below to 1 and delete this paragraph: this
#     script has no standing "grace period" for anything (see the header),
#     and this is a rollout gate, not one.
# =============================================================================

ZOOM_RANGE_ENABLED="${PHASE3_CHECK_ZOOM_RANGE:-0}"
if [ "$SELF_TEST" -eq 1 ]; then
	ZOOM_RANGE_ENABLED=1
fi

ZOOM_RANGE_RASTER_ID="gwl-fcs30d/gwl-fcs30d/mosaic/data"
ZOOM_RANGE_PRESET="classes"

if [ "$ZOOM_RANGE_ENABLED" -eq 1 ]; then
	# (a) below the item floor: the overview COG renders, where §17's hard
	# floor used to answer 204.
	OVERVIEW_TILE_URL="$BASE/raster/$ZOOM_RANGE_RASTER_ID/$ZOOM_RANGE_PRESET/4/11/4.png"
	OVERVIEW_TILE_BODY="$WORK_DIR/overview-tile.png"
	log "==> GET $OVERVIEW_TILE_URL (below the mosaic's item floor: the overview COG)"
	overview_tile_status="$(fetch "$OVERVIEW_TILE_URL" "$OVERVIEW_TILE_BODY")"
	check_raster_headers "$OVERVIEW_TILE_URL" "$OVERVIEW_TILE_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$overview_tile_status"
	if [ "$overview_tile_status" = "200" ]; then
		overview_tile_valid="$(check_tile_body "$OVERVIEW_TILE_BODY")"
		if [ "$overview_tile_valid" = "OK" ]; then
			pass
		else
			fail "$OVERVIEW_TILE_URL: $overview_tile_valid"
		fi
	elif [ "$overview_tile_status" = "429" ]; then
		: # already recorded once by fetch() via RATE_LIMITED_FILE
	else
		fail "$OVERVIEW_TILE_URL: status $overview_tile_status, expected 200 (the overview fallback below minzoom, #36 G3)"
	fi

	# (b) above the GSD-derived ceiling: refused, with no read at all.
	# --self-test note: same limitation assertion 5's below-minzoom check
	# documents -- plain `python3 -m http.server` cannot answer one path
	# with a bare 204, and the fixture tree deliberately has no file here,
	# so self-test compares against 404 instead of the live 204. The logic
	# under test (does this script compare the status it got to the status
	# it expected) is identical either way.
	OVER_ZOOM_TILE_URL="$BASE/raster/$ZOOM_RANGE_RASTER_ID/$ZOOM_RANGE_PRESET/14/11264/4096.png"
	OVER_ZOOM_TILE_BODY="$WORK_DIR/over-zoom-tile.png"
	log "==> GET $OVER_ZOOM_TILE_URL (above the GSD-derived maxzoom)"
	over_zoom_tile_status="$(fetch "$OVER_ZOOM_TILE_URL" "$OVER_ZOOM_TILE_BODY")"
	if [ "$SELF_TEST" -eq 1 ]; then
		expected_over_zoom_status="404"
		log "    (--self-test: expecting 404, not the live 204 -- see the comment above this check)"
	else
		expected_over_zoom_status="204"
		check_raster_headers "$OVER_ZOOM_TILE_URL" "$OVER_ZOOM_TILE_BODY.headers" "$MUTABLE_CACHE_CONTROL" "$over_zoom_tile_status"
	fi
	if [ "$over_zoom_tile_status" = "$expected_over_zoom_status" ]; then
		pass
	elif [ "$over_zoom_tile_status" = "429" ]; then
		: # already recorded once by fetch() via RATE_LIMITED_FILE
	else
		fail "$OVER_ZOOM_TILE_URL: status $over_zoom_tile_status, expected $expected_over_zoom_status (the zoom ceiling, #36 G3)"
	fi
else
	log "==> SKIP assertion 10 (mosaic zoom range, #36 G3/#40): not live until the"
	log "    first sync run after #40 deploys -- set PHASE3_CHECK_ZOOM_RANGE=1 to run it"
fi

# --- summary ------------------------------------------------------------------

REQUEST_COUNT="$(wc -c <"$REQUEST_COUNT_FILE" | tr -d ' ')"

# Fold every 429 fetch() already printed (see its own comment) into
# FAILURES now, in the main shell -- every subshell that could have hit
# one has long since exited by this point, so this is the one safe place
# to count them.
RATE_LIMITED_COUNT="$(wc -l <"$RATE_LIMITED_FILE" | tr -d ' ')"
if [ "$RATE_LIMITED_COUNT" -gt 0 ]; then
	FAILURES=$((FAILURES + RATE_LIMITED_COUNT))
fi

log ""
log "base:        $BASE"
log "self-test:   $SELF_TEST"
log "requests:    $REQUEST_COUNT (WAF budget: 300/5min per IP, Task 12; this script stays well under half of it every run)"
log "checks:      $CHECKS passed"
log "failures:    $FAILURES"

if [ "$FAILURES" -ne 0 ]; then
	exit 1
fi
log "OK"
