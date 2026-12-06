#!/usr/bin/env bash
#
# Phase 2 end-to-end check: one tile, byte-identical through all three URL
# forms (XYZ, WMTS, OGC API - Tiles), plus a labelled-render sanity check.
#
# This is docs/plan.md's Phase 2 check, minus the parts only a human can do
# (desktop GIS, Task 19). It does NOT trust the route grammar in
# docs/contracts.md §2/§15/§16 and re-derive URLs from that text -- it reads
# the WMTS ResourceURL template and the OGC `item` link templates straight
# out of the PUBLISHED DOCUMENTS, substitutes one tile's {z}/{x}/{y} into
# each, and fetches all three plus the plain XYZ route and the rendered PNG.
# The point is to catch TEMPLATE DRIFT -- a published document whose own
# template no longer points at the route that actually serves the tile --
# not just "is the route up".
#
# Checks, for one tileset ("--catalog ID", default gaul-geoparquet/l1 --
# despite the flag name, ID is the full tileset ID `{catalog}/{collection
# path}`, contracts.md §1; the catalog used for the WMTS/OGC catalog-level
# routes is its first path segment):
#
#   1. GET the OGC tileset document
#      (/ogc/{catalog}/collections/{tileset ID}/tiles/WebMercatorQuad --
#      contracts.md §16: collectionId IS the tileset ID, so the catalog
#      segment appears twice whenever the tileset ID itself starts with the
#      catalog name, which it always does) and extract its `item` link
#      templates for application/vnd.mapbox-vector-tile and image/png.
#   2. GET the WMTS capabilities document
#      (/wmts/{catalog}/1.0.0/WMTSCapabilities.xml) and extract the
#      ResourceURL template of the given layer's given style (default
#      style "style" -- not a flag today, matching Task 16's brief).
#   3. Substitute {z}=4,{x}=8,{y}=5 (both the OGC lowercase-initial and the
#      WMTS TitleCase placeholder spelling) into each template -- and
#      assert the substitution actually consumed a placeholder (review
#      round 1, M4: a leftover "{...}" is reported as a broken template,
#      not left to degrade into a silent, confusing 404) -- fetch all
#      three plus the plain XYZ /vector/.../4/8/5.mvt and the rendered
#      /rendered/.../4/8/5.png, and assert, after first checking EVERY
#      body against a minimum validity floor (review round 1, C1 -- see
#      below):
#        - the OGC mvt template's bytes == the XYZ bytes (SHA-256 printed)
#        - the WMTS ResourceURL's bytes == the OGC png template's bytes ==
#          the /rendered bytes (SHA-256 printed)
#   4. A labelled render: GET /rendered/basemaps/protomaps-light/5/16/10.png
#      and assert it is a 256x256 PNG over 1,000 bytes with more than 16
#      distinct colours, not a single uniform colour, AND (review round 1,
#      I1) that it contains pixels close to one of THIS style's own
#      declared symbol-layer text-colors (GET
#      /basemaps/styles/protomaps-light.json first and extract them) --
#      see the "labelled render" section below for exactly what this does
#      and does not prove; it is weaker than true label detection and says
#      so explicitly rather than implying more precision than it has.
#   5. Foreign style URL (review focus: SSRF via the rasterizer's query
#      string, contracts.md §14): the clean rendered URL with
#      `?url=http://169.254.169.254/latest/meta-data/` appended must come
#      back byte-identical to the clean fetch (the shim never reads the
#      query string); a URL with an attacker-controlled STYLE PATH
#      (`/rendered/https:%2F%2Fevil.test%2Fstyle.json/...`) must 404.
#   6. Every tile-bytes response above (the XYZ, OGC-template, WMTS-
#      template and /rendered fetches) carries
#      `access-control-allow-origin: *` and the mutable tile Cache-Control
#      string that contracts.md §4 and §14 both specify, verbatim:
#      "public, max-age=300, s-maxage=86400, stale-while-revalidate=86400,
#      stale-if-error=604800".
#
# VALIDITY FLOOR (review round 1, C1). A 0-byte HTTP 200 body makes
# sha256("")==sha256(""), which would otherwise pass every cross-route
# byte-equality assertion above trivially -- a dead/corrupted service
# reported as "OK". Every body compared by assertions 3 and 5 is checked
# first (non-empty, plus a cheap PNG-signature/MVT-protobuf-plausibility
# sniff -- see check_tile_body() below) and a failed floor is reported as
# its own failure, before any hash is even computed.
#
# --self-test runs every assertion above against a tiny local fixture tree
# (scripts/tests/fixtures/phase2-check/) served by `python3 -m
# http.server`, with no network at all -- this is what proves the
# comparison logic itself (JSON/XML template extraction, placeholder
# substitution, SHA-256 comparison, the validity floor, a from-scratch PNG
# decoder for the colour/label checks, since Pillow is not a dependency
# here) in CI's offline job, PLUS (review round 1, I2) a direct regression
# check of http_get()/header_value() against the fixture server's real
# "header absent" response and a real "connection refused" port -- the two
# cases whose pipefail bugs were found only by a manual non-self-test run
# during review, with no automated coverage before this round. Plain
# `python3 -m http.server` cannot be told to set Access-Control-Allow-
# Origin or a custom Cache-Control, so --self-test skips assertion 6
# itself (noted in its output) and exercises everything else for real.
#
# LIVE RUN STATUS (2026-12-06): this will FAIL against the real site today.
# The /rendered route and the wmts/ogc documents are generated by Task 15
# (DONE, commits 5a5f9f5..9a3ed1b) but have not been rolled out to
# production yet -- that is Task 12 (ROLLOUT), which is parked for the
# project owner. Until Task 12 deploys and a sync has published, every live
# route this script hits 404s, so the live run fails loudly and clearly
# (not a silent skip -- "exit 0 only when every assertion holds" per this
# task's brief) with each failing URL named. Re-run after Task 12 + a sync.
# NOTE: there is no code-level "grace period" anywhere in this script --
# a pre-rollout 404 and a genuine post-rollout regression fail exactly the
# same way; telling them apart is for whoever reads the failing URLs and
# status codes, not something this script tries to automate.
#
# Usage: scripts/phase2-check.sh [--base URL] [--catalog ID]
#        scripts/phase2-check.sh --self-test
# Requires: curl, python3 (stdlib only -- no Pillow, no third-party
# packages). bash 3.2 compatible; shellcheck clean. Read-only GETs only;
# no AWS credentials of any kind are used or needed.

set -euo pipefail

DEFAULT_BASE="https://tiles.portolan-sdi.org"
DEFAULT_TILESET="gaul-geoparquet/l1"
STYLE_ID="style"
Z=4
X=8
Y=5

BASE="$DEFAULT_BASE"
TILESET="$DEFAULT_TILESET"
SELF_TEST=0
BASE_SET=0
TILESET_SET=0

usage() {
	cat <<'EOF'
Usage:
  scripts/phase2-check.sh [--base URL] [--catalog ID]
      Checks one tile through the XYZ, WMTS and OGC API - Tiles URL forms
      against a live deployment, plus a labelled render.
      --base URL     Base URL of the deployment (default
                     https://tiles.portolan-sdi.org).
      --catalog ID   The full tileset ID to check, `{catalog}/{collection
                     path}` (contracts.md §1; default gaul-geoparquet/l1).
                     Its first path segment is used as the catalog for the
                     WMTS/OGC catalog-level document routes.

  scripts/phase2-check.sh --self-test
      Runs every assertion against the committed fixture tree
      (scripts/tests/fixtures/phase2-check/) served locally by
      `python3 -m http.server`. No network access. Mutually exclusive with
      --base/--catalog (the fixture tree is fixed).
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
	--catalog)
		if [ "$#" -lt 2 ]; then
			printf '%s\n' "--catalog needs an ID" >&2
			exit 2
		fi
		TILESET="$2"
		TILESET_SET=1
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

if [ "$SELF_TEST" -eq 1 ] && { [ "$BASE_SET" -eq 1 ] || [ "$TILESET_SET" -eq 1 ]; }; then
	printf '%s\n' "--self-test cannot be combined with --base or --catalog (the fixture tree is fixed)" >&2
	exit 2
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CATALOG="${TILESET%%/*}"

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

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/portolan-phase2-check.XXXXXX")"

# --- self-test fixture server -----------------------------------------------
#
# The fixture tree's JSON/XML documents embed the literal token __BASE__ in
# place of an absolute base URL (contracts.md's documents always carry an
# absolute PUBLIC_BASE, which this script's extraction logic takes exactly
# as a live document would hand it over -- no path-only rebasing trick that
# could silently hide a real PUBLIC_BASE/--base mismatch). Self-test copies
# the fixtures into a scratch directory and substitutes the one port it
# actually bound, so the exact same extraction/substitution/fetch code runs
# in both modes.

if [ "$SELF_TEST" -eq 1 ]; then
	FIXTURE_SRC="$REPO_ROOT/scripts/tests/fixtures/phase2-check"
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
	TILESET="$DEFAULT_TILESET"
	CATALOG="${TILESET%%/*}"

	# __BASE__ -> the real ephemeral base, in the JSON/XML documents only
	# (the .mvt/.png fixtures are opaque bytes with no text to rewrite).
	find "$FIXTURE_DIR" \( -name '*.xml' -o -name 'WebMercatorQuad' \) -print0 |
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

# $1 body path, $2 kind ("mvt" or "png"). Prints "OK" or "FAIL: <reason>".
# Review round 1, C1: a 0-byte HTTP-200 body made sha256("")==sha256("")
# pass every cross-route equality assertion below -- a dead/corrupted
# service would have printed "OK". This is a validity FLOOR, called before
# every hash comparison: non-empty, plus a cheap format sniff (never a
# real PNG/MVT decode beyond what's needed to catch a truncated/garbage
# body). It intentionally does NOT fully validate the tile's content is
# geometrically correct -- that's what the SHA-256 cross-route comparison
# is for.
check_tile_body() {
	python3 -I - "$1" "$2" <<'PY'
import sys

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def check_png(data):
	# signature (8 bytes) + a 13-byte IHDR chunk (4 length + 4 type + 13
	# data + 4 crc = 25) = 33 bytes minimum for ANY valid PNG.
	if len(data) < 33:
		return f"too small ({len(data)} bytes) to contain a PNG signature + IHDR chunk"
	if data[:8] != PNG_SIGNATURE:
		return "bad PNG signature"
	length = int.from_bytes(data[8:12], "big")
	chunk_type = data[12:16]
	if chunk_type != b"IHDR" or length != 13:
		return "first chunk after the signature is not a 13-byte IHDR"
	return None


def check_mvt(data):
	if len(data) == 0:
		return "empty body"
	if data[:2] == b"\x1f\x8b":
		# contracts.md §4 says the gateway always decompresses (no
		# Content-Encoding on a tile response), so this shouldn't occur
		# in practice -- accepted defensively rather than false-failing.
		return None
	# Best-effort protobuf plausibility (NOT a full MVT/protobuf decode):
	# the first byte must be a sane field tag (nonzero field number, a
	# real wire type), and if that first field is length-delimited, its
	# varint length must fit in the remaining bytes. A real MVT tile's
	# first field is almost always Layer (field 3, wire type 2).
	first = data[0]
	wire_type = first & 0x07
	field_num = first >> 3
	if field_num == 0 or wire_type not in (0, 1, 2, 5):
		return "first byte is not a plausible protobuf field tag"
	if wire_type == 2:
		pos = 1
		shift = 0
		length = 0
		for _ in range(10):
			if pos >= len(data):
				return "truncated varint length"
			byte = data[pos]
			length |= (byte & 0x7F) << shift
			pos += 1
			if not (byte & 0x80):
				break
			shift += 7
		else:
			return "varint length too long"
		if length > len(data) - pos:
			return "length-delimited field claims more bytes than the body has"
	return None


path, kind = sys.argv[1], sys.argv[2]
with open(path, "rb") as fh:
	data = fh.read()

if kind == "png":
	reason = check_png(data)
elif kind == "mvt":
	reason = check_mvt(data)
else:
	print(f"FAIL: unknown kind {kind!r}")
	sys.exit(0)

print("OK" if reason is None else f"FAIL: {reason}")
PY
}

# $1 url, $2 output body path, $3 output headers path. Prints the HTTP
# status code. Never lets a curl failure (DNS, connection refused) trip
# `set -e` -- it is reported as status "000", same as e2e-local.sh's
# convention. (curl's own -w already prints "000" on a failed transfer,
# so the fallback below only covers the case where curl produced no
# output at all -- chaining `|| printf '000'` straight onto the curl
# command would print twice, once from curl's own -w output and once from
# the fallback, for "000000".)
http_get() {
	code="$(curl -sS -o "$2" -D "$3" -w '%{http_code}' "$1" 2>/dev/null)" || true
	if [ -z "$code" ]; then
		code="000"
	fi
	printf '%s' "$code"
}

# $1 headers file, $2 header name (no colon, matched case-insensitively).
# Prints the trimmed value of the first matching header, or nothing. A
# header that is simply absent is an expected, valid outcome (the caller
# compares it and fails the assertion) -- with `set -o pipefail`, grep
# finding no match makes the WHOLE pipeline's status its 1 even though
# every later stage exits 0, so the trailing `|| true` is required, not
# decorative.
header_value() {
	grep -i "^$2:" "$1" 2>/dev/null | head -1 | sed -E 's/^[^:]*:[[:space:]]*//' | tr -d '\r\n' || true
}

MUTABLE_CACHE_CONTROL="public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800"

# $1 url, $2 headers file. Skipped entirely in --self-test (plain
# `python3 -m http.server` cannot be told to send these headers) -- noted
# once up front instead of once per URL.
check_tile_headers() {
	if [ "$SELF_TEST" -eq 1 ]; then
		return 0
	fi
	url="$1"
	headers="$2"
	cors="$(header_value "$headers" "access-control-allow-origin")"
	if [ "$cors" = "*" ]; then
		pass
	else
		fail "$url: access-control-allow-origin is '$cors', expected '*'"
	fi
	cache_control="$(header_value "$headers" "cache-control")"
	if [ "$cache_control" = "$MUTABLE_CACHE_CONTROL" ]; then
		pass
	else
		fail "$url: cache-control is '$cache_control', expected '$MUTABLE_CACHE_CONTROL'"
	fi
}

# $1 url, $2 body output path. Prints the HTTP status code; fetches
# headers into "$2.headers" (check_tile_headers's input).
fetch() {
	url="$1"
	out="$2"
	status="$(http_get "$url" "$out" "$out.headers")"
	printf '%s' "$status"
}

# --- self-test only: regression coverage for the two pipefail bugs (I2, --
# review round 1) -----------------------------------------------------------
#
# Both bugs were found by manually running the non-self-test code path
# against a local stand-in server, not by --self-test itself -- neither
# had a regression test. These two checks exercise http_get() and
# header_value() for real, through the same fixture server --self-test
# already starts (which never sends access-control-allow-origin/
# cache-control -- exactly the "reachable but header absent" case) plus a
# second, deliberately unlistened port (the "connection refused" case),
# so a future reintroduction of either bug fails --self-test instead of
# only surfacing on the next live run.

if [ "$SELF_TEST" -eq 1 ]; then
	log "==> self-test: http_get/header_value regression coverage (review round 1, I2)"

	# "Reachable but header absent": header_value() must return an empty
	# string, not abort the whole script under `set -o pipefail` (the bug
	# fixed in review round 1 -- grep finding no match made the ENTIRE
	# pipeline's exit status 1 even though every later stage succeeded).
	ABSENT_HEADERS_BODY="$WORK_DIR/i2-absent-headers-probe.bin"
	absent_status="$(fetch "$BASE/vector/gaul-geoparquet/l1/4/8/5.mvt" "$ABSENT_HEADERS_BODY")"
	if [ "$absent_status" = "200" ]; then
		cors_probe="$(header_value "$ABSENT_HEADERS_BODY.headers" "access-control-allow-origin")"
		if [ -z "$cors_probe" ]; then
			pass
		else
			fail "self-test regression (I2): header_value returned '$cors_probe' for a header the fixture server never sends"
		fi
	else
		fail "self-test regression (I2) setup: could not fetch $BASE/vector/gaul-geoparquet/l1/4/8/5.mvt (status $absent_status)"
	fi

	# "Connection refused": http_get() must report status "000" exactly
	# once -- not "000000" (the double-print bug fixed in review round 1:
	# curl's own -w already writes "000" on a failed transfer, so a bare
	# `|| printf '000'` tacked onto it printed twice) -- and must not trip
	# `set -e`. A port just closed by this same process is about as close
	# to a guaranteed "nothing is listening" as a test can get without
	# relying on a reserved/platform-specific port number.
	CLOSED_PORT="$(python3 -I -c '
import socket

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
port = sock.getsockname()[1]
sock.close()
print(port)
')"
	REFUSED_BODY="$WORK_DIR/i2-refused-probe.bin"
	refused_status="$(http_get "http://127.0.0.1:$CLOSED_PORT/" "$REFUSED_BODY" "$REFUSED_BODY.headers")"
	if [ "$refused_status" = "000" ]; then
		pass
	else
		fail "self-test regression (I2): http_get against a closed port returned '$refused_status', expected exactly '000'"
	fi
fi

# --- extraction: OGC tileset document (contracts.md §16) --------------------

OGC_DOC_URL="$BASE/ogc/$CATALOG/collections/$TILESET/tiles/WebMercatorQuad"
OGC_DOC_BODY="$WORK_DIR/ogc-tiles-document.json"
log "==> GET $OGC_DOC_URL"
ogc_status="$(fetch "$OGC_DOC_URL" "$OGC_DOC_BODY")"

MVT_HREF_FILE="$WORK_DIR/mvt-href.txt"
PNG_HREF_FILE="$WORK_DIR/png-href.txt"
: >"$MVT_HREF_FILE"
: >"$PNG_HREF_FILE"
OGC_TEMPLATES_OK=0
if [ "$ogc_status" = "200" ]; then
	if python3 -I - "$OGC_DOC_BODY" "$MVT_HREF_FILE" "$PNG_HREF_FILE" <<'PY'
import json
import sys

doc_path, mvt_out, png_out = sys.argv[1], sys.argv[2], sys.argv[3]
with open(doc_path, "rb") as fh:
	doc = json.load(fh)

links = doc.get("links")
if not isinstance(links, list):
	print("error: OGC tileset document has no 'links' array", file=sys.stderr)
	sys.exit(1)

mvt_href = ""
png_href = ""
for link in links:
	if not isinstance(link, dict) or link.get("rel") != "item":
		continue
	link_type = link.get("type")
	href = link.get("href")
	if not isinstance(href, str):
		continue
	if link_type == "application/vnd.mapbox-vector-tile" and not mvt_href:
		mvt_href = href
	elif link_type == "image/png" and not png_href:
		png_href = href

if not mvt_href:
	print("error: no item link with type application/vnd.mapbox-vector-tile", file=sys.stderr)
	sys.exit(1)
if not png_href:
	print("error: no item link with type image/png", file=sys.stderr)
	sys.exit(1)

with open(mvt_out, "w", encoding="utf-8") as fh:
	fh.write(mvt_href)
with open(png_out, "w", encoding="utf-8") as fh:
	fh.write(png_href)
PY
	then
		OGC_TEMPLATES_OK=1
		pass
	else
		fail "$OGC_DOC_URL: fetched OK but its item link templates could not be extracted (see stderr above)"
	fi
else
	fail "$OGC_DOC_URL: status $ogc_status, expected 200 -- cannot extract the OGC item link templates"
fi
MVT_TEMPLATE="$(cat "$MVT_HREF_FILE")"
PNG_TEMPLATE="$(cat "$PNG_HREF_FILE")"

# --- extraction: WMTS capabilities document (contracts.md §15) --------------

WMTS_DOC_URL="$BASE/wmts/$CATALOG/1.0.0/WMTSCapabilities.xml"
WMTS_DOC_BODY="$WORK_DIR/wmts-capabilities.xml"
log "==> GET $WMTS_DOC_URL"
wmts_status="$(fetch "$WMTS_DOC_URL" "$WMTS_DOC_BODY")"

WMTS_TEMPLATE_FILE="$WORK_DIR/wmts-template.txt"
: >"$WMTS_TEMPLATE_FILE"
WMTS_TEMPLATE_OK=0
if [ "$wmts_status" = "200" ]; then
	if python3 -I - "$WMTS_DOC_BODY" "$TILESET" "$STYLE_ID" "$WMTS_TEMPLATE_FILE" <<'PY'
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
	# contracts.md §15 / sync/.../wmts.py _add_layer: one <ResourceURL> per
	# <Style>, written in the SAME ORDER as the styles -- no attribute ties
	# a ResourceURL back to a style identifier, so position is the only
	# correspondence there is.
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
		fail "$WMTS_DOC_URL: fetched OK but the ResourceURL template for layer '$TILESET' style '$STYLE_ID' could not be extracted (see stderr above)"
	fi
else
	fail "$WMTS_DOC_URL: status $wmts_status, expected 200 -- cannot extract the WMTS ResourceURL template"
fi
WMTS_TEMPLATE="$(cat "$WMTS_TEMPLATE_FILE")"

# --- substitute {z}=4,{x}=8,{y}=5 into every template ------------------------
#
# Two placeholder spellings: OGC API - Tiles' lowercase-initial
# {tileMatrix}/{tileCol}/{tileRow} (contracts.md §16) and WMTS's TitleCase
# {TileMatrix}/{TileCol}/{TileRow} (contracts.md §15).

# Review round 1, M4: substitute() itself stays a pure string transform
# (it is called inside "$(...)", a subshell -- a fail()/pass() call in
# there would increment a counter that vanishes with the subshell, never
# reaching the main shell's FAILURES/CHECKS). The caller below checks for
# a leftover "{" afterward instead: a template that never had the
# placeholder it was supposed to have (wrong casing, a typo, an extra
# wrapping) leaves one behind, and that is a strictly more useful
# diagnostic ("extraction/substitution produced a broken template") than
# letting curl silently degrade it to a literal path segment and 404.
substitute() {
	template="$1"
	template="${template//\{tileMatrix\}/$Z}"
	template="${template//\{tileCol\}/$X}"
	template="${template//\{tileRow\}/$Y}"
	template="${template//\{TileMatrix\}/$Z}"
	template="${template//\{TileCol\}/$X}"
	template="${template//\{TileRow\}/$Y}"
	printf '%s' "$template"
}

# $1 label (for the error message), $2 original template, $3 substituted
# URL. Returns 1 (and calls fail()) if $3 still contains an unresolved
# "{...}" placeholder.
check_substitution() {
	case "$3" in
	*'{'*)
		fail "$1: template still has an unresolved placeholder after substitution: '$2' -> '$3'"
		return 1
		;;
	esac
	return 0
}

MVT_URL=""
PNG_URL=""
if [ "$OGC_TEMPLATES_OK" -eq 1 ]; then
	MVT_URL="$(substitute "$MVT_TEMPLATE")"
	if ! check_substitution "OGC mvt item template" "$MVT_TEMPLATE" "$MVT_URL"; then
		MVT_URL=""
	fi
	PNG_URL="$(substitute "$PNG_TEMPLATE")"
	if ! check_substitution "OGC png item template" "$PNG_TEMPLATE" "$PNG_URL"; then
		PNG_URL=""
	fi
fi
WMTS_URL=""
if [ "$WMTS_TEMPLATE_OK" -eq 1 ]; then
	WMTS_URL="$(substitute "$WMTS_TEMPLATE")"
	if ! check_substitution "WMTS ResourceURL template" "$WMTS_TEMPLATE" "$WMTS_URL"; then
		WMTS_URL=""
	fi
fi

XYZ_URL="$BASE/vector/$TILESET/$Z/$X/$Y.mvt"
RENDERED_URL="$BASE/rendered/$TILESET/$STYLE_ID/$Z/$X/$Y.png"

# --- fetch all five and compare SHA-256 --------------------------------------

XYZ_BODY="$WORK_DIR/xyz.mvt"
log "==> GET $XYZ_URL (plain XYZ)"
xyz_status="$(fetch "$XYZ_URL" "$XYZ_BODY")"

RENDERED_BODY="$WORK_DIR/rendered.png"
log "==> GET $RENDERED_URL (plain /rendered)"
rendered_status="$(fetch "$RENDERED_URL" "$RENDERED_BODY")"

MVT_TEMPLATE_BODY="$WORK_DIR/mvt-template.mvt"
MVT_TEMPLATE_STATUS="000"
if [ -n "$MVT_URL" ]; then
	log "==> GET $MVT_URL (OGC mvt item template, substituted)"
	MVT_TEMPLATE_STATUS="$(fetch "$MVT_URL" "$MVT_TEMPLATE_BODY")"
fi

PNG_TEMPLATE_BODY="$WORK_DIR/png-template.png"
PNG_TEMPLATE_STATUS="000"
if [ -n "$PNG_URL" ]; then
	log "==> GET $PNG_URL (OGC png item template, substituted)"
	PNG_TEMPLATE_STATUS="$(fetch "$PNG_URL" "$PNG_TEMPLATE_BODY")"
fi

WMTS_RESOURCE_BODY="$WORK_DIR/wmts-resource.png"
WMTS_RESOURCE_STATUS="000"
if [ -n "$WMTS_URL" ]; then
	log "==> GET $WMTS_URL (WMTS ResourceURL template, substituted)"
	WMTS_RESOURCE_STATUS="$(fetch "$WMTS_URL" "$WMTS_RESOURCE_BODY")"
fi

# Assertion: the OGC mvt template's bytes == the XYZ bytes. Review round
# 1, C1: both bodies must pass the validity floor BEFORE hashing -- a
# 0-byte 200 response makes sha256("")==sha256("") and would otherwise
# pass this assertion trivially, exactly the false-"OK" the review caught.
if [ "$xyz_status" = "200" ] && [ "$MVT_TEMPLATE_STATUS" = "200" ]; then
	xyz_valid="$(check_tile_body "$XYZ_BODY" mvt)"
	mvt_valid="$(check_tile_body "$MVT_TEMPLATE_BODY" mvt)"
	if [ "$xyz_valid" = "OK" ] && [ "$mvt_valid" = "OK" ]; then
		xyz_hash="$(sha256_of "$XYZ_BODY")"
		mvt_hash="$(sha256_of "$MVT_TEMPLATE_BODY")"
		log "    XYZ sha256:            $xyz_hash  ($XYZ_URL)"
		log "    OGC mvt template sha256: $mvt_hash  ($MVT_URL)"
		if [ "$xyz_hash" = "$mvt_hash" ]; then
			pass
		else
			fail "OGC mvt template bytes != XYZ bytes: $mvt_hash != $xyz_hash"
		fi
	else
		fail "tile body failed the validity floor before comparison: XYZ ($XYZ_URL): $xyz_valid; OGC mvt template ($MVT_URL): $mvt_valid"
	fi
else
	fail "cannot compare the OGC mvt template to the XYZ route: XYZ status $xyz_status, OGC mvt template status $MVT_TEMPLATE_STATUS (expected 200/200)"
fi

# Assertion: WMTS ResourceURL bytes == OGC png template bytes == /rendered
# bytes. Same C1 validity floor as above, on all three bodies.
if [ "$rendered_status" = "200" ] && [ "$PNG_TEMPLATE_STATUS" = "200" ] && [ "$WMTS_RESOURCE_STATUS" = "200" ]; then
	rendered_valid="$(check_tile_body "$RENDERED_BODY" png)"
	png_valid="$(check_tile_body "$PNG_TEMPLATE_BODY" png)"
	wmts_valid="$(check_tile_body "$WMTS_RESOURCE_BODY" png)"
	if [ "$rendered_valid" = "OK" ] && [ "$png_valid" = "OK" ] && [ "$wmts_valid" = "OK" ]; then
		rendered_hash="$(sha256_of "$RENDERED_BODY")"
		png_hash="$(sha256_of "$PNG_TEMPLATE_BODY")"
		wmts_hash="$(sha256_of "$WMTS_RESOURCE_BODY")"
		log "    /rendered sha256:         $rendered_hash  ($RENDERED_URL)"
		log "    OGC png template sha256:  $png_hash  ($PNG_URL)"
		log "    WMTS ResourceURL sha256:  $wmts_hash  ($WMTS_URL)"
		if [ "$rendered_hash" = "$png_hash" ] && [ "$png_hash" = "$wmts_hash" ]; then
			pass
		else
			fail "rendered/OGC-png/WMTS bytes are not all equal: rendered=$rendered_hash ogc_png=$png_hash wmts=$wmts_hash"
		fi
	else
		fail "tile body failed the validity floor before comparison: /rendered ($RENDERED_URL): $rendered_valid; OGC png template ($PNG_URL): $png_valid; WMTS ResourceURL ($WMTS_URL): $wmts_valid"
	fi
else
	fail "cannot compare rendered/OGC-png/WMTS: /rendered status $rendered_status, OGC png template status $PNG_TEMPLATE_STATUS, WMTS ResourceURL status $WMTS_RESOURCE_STATUS (expected 200/200/200)"
fi

check_tile_headers "$XYZ_URL" "$XYZ_BODY.headers"
check_tile_headers "$RENDERED_URL" "$RENDERED_BODY.headers"
if [ -n "$MVT_URL" ]; then
	check_tile_headers "$MVT_URL" "$MVT_TEMPLATE_BODY.headers"
fi
if [ -n "$PNG_URL" ]; then
	check_tile_headers "$PNG_URL" "$PNG_TEMPLATE_BODY.headers"
fi
if [ -n "$WMTS_URL" ]; then
	check_tile_headers "$WMTS_URL" "$WMTS_RESOURCE_BODY.headers"
fi
if [ "$SELF_TEST" -eq 1 ]; then
	log "    (--self-test: skipped the access-control-allow-origin/cache-control"
	log "    header check above -- plain python3 -m http.server cannot be told"
	log "    to send those headers; this is exercised live only)"
fi

# --- labelled render: /rendered/basemaps/protomaps-light/5/16/10.png --------
#
# Review round 1, I1: ">16 distinct colours" alone proves the tile is not
# BLANK, not that it is LABELLED -- any real basemap tile at this zoom
# clears 16 colours from anti-aliased polygon/line edges alone, with or
# without a single glyph rendering. Strengthened with a check grounded in
# THIS style's own declared label colours, not a guessed universal
# heuristic: GET the style document the rasterizer actually renders this
# tile from (/basemaps/styles/protomaps-light.json, contracts.md §14),
# collect every symbol layer's plain `text-color`, and look for pixels
# close to one of them. Deliberately `text-color` only, never
# `text-halo-color`: checked against the real style
# (basemaps/styles/protomaps-light.json) and `text-halo-color` values are
# reused verbatim as adjacent fill colours by design (e.g. the "earth"
# fill and the "places_country" halo are both literally #e2dfda, and
# "water" fill / "water_label_ocean" halo are both #80deea) -- matching on
# halo colour would trivially "find labels" on ordinary land/water
# background with no label anywhere. `text-color` values were checked
# against every other paint colour in the same file and found no
# collision; the closest any text-color comes to a non-text-color is
# #b3b3b3 vs #adadad, Euclidean distance ~10.4, so the ±4-per-channel
# tolerance below (worst case ~6.9) stays safely clear of that.
#
# What this DOES prove: the tile contains pixels coloured the way this
# style's label layers are configured to draw glyph fills. What it does
# NOT prove: that those pixels are actually glyph shapes rather than a
# coincidental near-match elsewhere, or that a MISSING expected label at
# this specific tile is a regression rather than real sparse data (ocean/
# coastal tiles can legitimately have few or no labels). It also cannot
# currently be validated against a real chiitiler render -- no live access
# pre-rollout -- so the ">0 matching pixels" threshold is a conservative
# floor, not a calibrated one; both the style-fetch step and the pixel
# count are printed so a human can judge, and this is listed in
# docs/runbook/operations.md as a live-rollout item to re-verify.

LABEL_STYLE_URL="$BASE/basemaps/styles/protomaps-light.json"
LABEL_STYLE_BODY="$WORK_DIR/protomaps-light-style.json"
log "==> GET $LABEL_STYLE_URL (style document, for the label-colour check)"
label_style_status="$(fetch "$LABEL_STYLE_URL" "$LABEL_STYLE_BODY")"

LABEL_COLORS_FILE="$WORK_DIR/label-text-colors.txt"
: >"$LABEL_COLORS_FILE"
LABEL_COLORS_OK=0
if [ "$label_style_status" = "200" ]; then
	if python3 -I - "$LABEL_STYLE_BODY" "$LABEL_COLORS_FILE" <<'PY'
import json
import sys

doc_path, out_path = sys.argv[1], sys.argv[2]
with open(doc_path, "rb") as fh:
	doc = json.load(fh)

layers = doc.get("layers")
colors = []
seen = set()
if isinstance(layers, list):
	for layer in layers:
		if not isinstance(layer, dict) or layer.get("type") != "symbol":
			continue
		paint = layer.get("paint")
		if not isinstance(paint, dict):
			continue
		value = paint.get("text-color")
		if not (isinstance(value, str) and value.startswith("#") and len(value) == 7):
			continue
		if value in seen:
			continue
		try:
			rgb = (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))
		except ValueError:
			continue
		seen.add(value)
		colors.append(rgb)

if not colors:
	print("error: no symbol layer has a plain #rrggbb text-color", file=sys.stderr)
	sys.exit(1)

with open(out_path, "w", encoding="utf-8") as fh:
	for r, g, b in colors:
		fh.write(f"{r},{g},{b}\n")
PY
	then
		LABEL_COLORS_OK=1
		pass
	else
		fail "$LABEL_STYLE_URL: fetched OK but no plain #rrggbb text-color could be extracted from its symbol layers"
	fi
else
	fail "$LABEL_STYLE_URL: status $label_style_status, expected 200 -- cannot run the style-grounded label colour check"
fi
LABEL_COLOR_TOLERANCE=4

LABEL_URL="$BASE/rendered/basemaps/protomaps-light/5/16/10.png"
LABEL_BODY="$WORK_DIR/label.png"
log "==> GET $LABEL_URL (labelled render)"
label_status="$(fetch "$LABEL_URL" "$LABEL_BODY")"
if [ "$label_status" = "200" ]; then
	pass
	label_size="$(wc -c <"$LABEL_BODY" | tr -d ' ')"
	if [ "$label_size" -gt 1000 ]; then
		pass
	else
		fail "$LABEL_URL: only $label_size bytes, expected > 1000"
	fi

	PNG_SUMMARY_FILE="$WORK_DIR/label-png-summary.txt"
	if python3 -I - "$LABEL_BODY" "$PNG_SUMMARY_FILE" "$LABEL_COLOR_TOLERANCE" "$LABEL_COLORS_FILE" <<'PY'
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


path, out_path, tolerance_s, colors_path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
tolerance = int(tolerance_s)

target_colors = []
try:
	with open(colors_path, "r", encoding="utf-8") as fh:
		for line in fh:
			line = line.strip()
			if not line:
				continue
			r, g, b = (int(part) for part in line.split(","))
			target_colors.append((r, g, b))
except FileNotFoundError:
	pass

with open(path, "rb") as fh:
	data = fh.read()
try:
	width, height, pixels = decode_png(data)
except (ValueError, zlib.error, struct.error) as exc:
	print(f"error: {exc}", file=sys.stderr)
	sys.exit(1)

distinct = len(set(pixels))

# Review round 1, I1: count pixels within `tolerance` per channel of one
# of this style's own declared symbol-layer text-colors (see the bash
# comment above this heredoc for why text-color, never text-halo-color).
label_pixels = 0
if target_colors:
	for px in pixels:
		r, g, b = px[0], px[1], px[2]
		for tr, tg, tb in target_colors:
			if abs(r - tr) <= tolerance and abs(g - tg) <= tolerance and abs(b - tb) <= tolerance:
				label_pixels += 1
				break

with open(out_path, "w", encoding="utf-8") as fh:
	fh.write(f"{width} {height} {distinct} {label_pixels} {len(target_colors)}\n")
PY
	then
		read -r label_width label_height label_colors label_text_pixels label_text_color_count <"$PNG_SUMMARY_FILE"
		log "    $LABEL_URL: ${label_width}x${label_height}, $label_colors distinct colours, $label_size bytes"
		log "    label-colour check: $label_text_pixels pixel(s) matched one of $label_text_color_count style text-colour(s) (tolerance ±$LABEL_COLOR_TOLERANCE)"
		if [ "$label_width" = "256" ] && [ "$label_height" = "256" ]; then
			pass
		else
			fail "$LABEL_URL: dimensions ${label_width}x${label_height}, expected 256x256"
		fi
		if [ "$label_colors" -gt 16 ]; then
			pass
		else
			fail "$LABEL_URL: only $label_colors distinct colours, expected > 16 (not blank -- see the header comment above for what this does and does not prove about labels)"
		fi
		if [ "$label_colors" -gt 1 ]; then
			pass
		else
			fail "$LABEL_URL: image is a single uniform colour"
		fi
		if [ "$LABEL_COLORS_OK" -eq 1 ]; then
			if [ "$label_text_pixels" -gt 0 ]; then
				pass
			else
				fail "$LABEL_URL: 0 pixels matched any of this style's $label_text_color_count declared text-colour(s) (tolerance ±$LABEL_COLOR_TOLERANCE) -- see the header comment above for this check's known limits"
			fi
		fi
	else
		fail "$LABEL_URL: could not be decoded as a PNG (see stderr above)"
	fi
else
	fail "$LABEL_URL: status $label_status, expected 200"
fi

# --- foreign style URL (review focus: SSRF via the query string) -----------

if [ "$rendered_status" = "200" ]; then
	FOREIGN_URL="${RENDERED_URL}?url=http://169.254.169.254/latest/meta-data/"
	FOREIGN_BODY="$WORK_DIR/foreign.png"
	log "==> GET $FOREIGN_URL (foreign ?url= query string, must be ignored)"
	foreign_status="$(fetch "$FOREIGN_URL" "$FOREIGN_BODY")"
	if [ "$foreign_status" = "200" ]; then
		# C1's validity floor again: both sides, not just the first
		# assertion's /rendered fetch -- a 0-byte clean fetch and a 0-byte
		# foreign fetch would otherwise match each other trivially.
		clean_valid="$(check_tile_body "$RENDERED_BODY" png)"
		foreign_valid="$(check_tile_body "$FOREIGN_BODY" png)"
		if [ "$clean_valid" = "OK" ] && [ "$foreign_valid" = "OK" ]; then
			clean_hash="$(sha256_of "$RENDERED_BODY")"
			foreign_hash="$(sha256_of "$FOREIGN_BODY")"
			if [ "$clean_hash" = "$foreign_hash" ]; then
				pass
			else
				fail "$FOREIGN_URL: bytes differ from the clean fetch ($foreign_hash != $clean_hash) -- the query string may be reaching the renderer"
			fi
		else
			fail "tile body failed the validity floor before comparison: clean $RENDERED_URL: $clean_valid; $FOREIGN_URL: $foreign_valid"
		fi
	else
		fail "$FOREIGN_URL: status $foreign_status, expected 200 (byte-identical to the clean fetch)"
	fi
else
	fail "cannot run the foreign-style-URL check: the clean /rendered fetch above did not return 200"
fi

EVIL_STYLE_URL="$BASE/rendered/https:%2F%2Fevil.test%2Fstyle.json/$Z/$X/$Y.png"
EVIL_STYLE_BODY="$WORK_DIR/evil-style.png"
log "==> GET $EVIL_STYLE_URL (attacker-controlled style path, must 404)"
evil_status="$(fetch "$EVIL_STYLE_URL" "$EVIL_STYLE_BODY")"
if [ "$evil_status" = "404" ]; then
	pass
else
	fail "$EVIL_STYLE_URL: status $evil_status, expected 404"
fi

# --- summary ------------------------------------------------------------------

log ""
log "base:      $BASE"
log "tileset:   $TILESET (catalog '$CATALOG', style '$STYLE_ID')"
log "self-test: $SELF_TEST"
log "checks:    $CHECKS passed"
log "failures:  $FAILURES"

if [ "$FAILURES" -ne 0 ]; then
	exit 1
fi
log "OK"
