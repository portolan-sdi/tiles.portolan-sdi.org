#!/usr/bin/env bash
#
# End-to-end check of the sync job and the gateway, locally.
#
# Builds one catalog's site tree with the real sync job (which reads the
# public registry and probes the publishers' PMTiles archives in place --
# read-only HTTPS GETs and range requests, nothing else), serves the built
# manifest/gateway.json with the gateway's own `local` binary, and then
# asserts the tile route's contract (docs/contracts.md §2 and §4) against
# every tileset in that catalog, plus that every generated JSON document
# parses and every TileJSON points at a real route.
#
# A tile the §4 size limits refuse (502) is counted and listed separately
# rather than failed: that is the contract's own answer for an archive
# needing a single read over 8 MiB (most often a large leaf directory) or
# whose tile decompresses over 4 MiB, and the real registry has both. Those
# tilesets are published but unservable, so the summary always states the
# count and lists them.
#
# Exit 0 requires BOTH that every non-502 check passed AND that the 502 set
# has not grown past `--expect-502 N`. With no `--expect-502` the 502 count
# is unlimited (reported, never fatal), so a first run can discover it; pass
# the number it printed to pin it, and a later run that makes a previously
# servable tile unservable fails.
#
# NOT RUN IN CI: it needs the network (the live registry and the
# publishers' buckets) and a release build of the Rust gateway, both of
# which the default test suite deliberately does without. Run it by hand
# before a release, or after changing either side of the manifest contract.
#
# Usage: scripts/e2e-local.sh [catalog] [--expect-502 N]
#        (default catalog: trimet; default: no limit on the 502 count)
#
# Requires: cargo, uv, curl, python3. bash 3.2 compatible; shellcheck clean.

set -euo pipefail

CATALOG="trimet"
EXPECT_502=""
while [ "$#" -gt 0 ]; do
	case "$1" in
	--expect-502)
		if [ "$#" -lt 2 ]; then
			printf '%s\n' "--expect-502 needs a number" >&2
			exit 2
		fi
		EXPECT_502="$2"
		case "$EXPECT_502" in
		'' | *[!0-9]*)
			printf '%s\n' "--expect-502 needs a non-negative integer, got '$EXPECT_502'" >&2
			exit 2
			;;
		esac
		shift 2
		;;
	--help | -h)
		printf '%s\n' "usage: $0 [catalog] [--expect-502 N]"
		exit 0
		;;
	-*)
		printf '%s\n' "unknown option '$1'" >&2
		exit 2
		;;
	*)
		if [ -n "${CATALOG_SET:-}" ]; then
			printf '%s\n' "only one catalog may be given (got '$CATALOG' and '$1')" >&2
			exit 2
		fi
		CATALOG="$1"
		CATALOG_SET=1
		shift
		;;
	esac
done
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GATEWAY_DIR="$REPO_ROOT/engines/pmtiles-gateway"
GATEWAY_BIN="$GATEWAY_DIR/target/release/local"
SITE_DIR=""
GATEWAY_PID=""
FAILURES=0
CHECKS=0
OVERSIZED=0
OVERSIZED_LIST=""

log() { printf '%s\n' "$*"; }
fail() {
	printf 'FAIL: %s\n' "$*" >&2
	FAILURES=$((FAILURES + 1))
}
pass() { CHECKS=$((CHECKS + 1)); }
# A 502 for a tile (or an archive) past contracts.md §4's size limits -- a
# single upstream read above 8 MiB, or a decompressed tile above 4 MiB -- is
# the contract's own answer, not a violation. It IS worth an operator's
# attention, so it is counted and listed separately rather than silently
# passed over: the real registry has archives with a 50 MB root directory
# and z0 tiles past 4 MiB, which no amount of gateway work can serve under
# these limits.
oversized() {
	OVERSIZED=$((OVERSIZED + 1))
	OVERSIZED_LIST="$OVERSIZED_LIST
  $1"
}

cleanup() {
	if [ -n "$GATEWAY_PID" ]; then
		kill "$GATEWAY_PID" 2>/dev/null || true
		wait "$GATEWAY_PID" 2>/dev/null || true
	fi
	if [ -n "$SITE_DIR" ] && [ -d "$SITE_DIR" ]; then
		rm -rf "$SITE_DIR"
	fi
}
trap cleanup EXIT INT TERM

for tool in cargo uv curl python3; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		log "$tool is required but not installed"
		exit 2
	fi
done

# --- build the gateway's local server ---------------------------------------

log "==> building the gateway's local binary (release)"
(cd "$GATEWAY_DIR" && cargo build --release --features local-server --bin local)

# --- build one catalog's site tree ------------------------------------------

SITE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/portolan-e2e.XXXXXX")"
OUT="$SITE_DIR/site"
log "==> building catalog '$CATALOG' into $OUT"
(cd "$REPO_ROOT" && uv run --project sync portolan-tiles-sync build \
	--catalog "$CATALOG" --skip-basemaps --out "$OUT")

GATEWAY_MANIFEST="$OUT/manifest/gateway.json"
if [ ! -f "$GATEWAY_MANIFEST" ]; then
	log "no $GATEWAY_MANIFEST was written; nothing to serve"
	exit 1
fi

# --- every written JSON document parses ------------------------------------

log "==> validating every written *.json"
if python3 - "$OUT" <<'PY'; then
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
paths = sorted(root.rglob("*.json"))
for path in paths:
    with path.open("rb") as handle:
        json.load(handle)
print(f"    {len(paths)} JSON documents parse")
PY
	pass
else
	fail "at least one written JSON document does not parse"
fi

# --- every TileJSON tiles template matches a contracts §2 route -------------

log "==> validating every TileJSON tiles template"
if python3 - "$OUT" <<'PY'; then
import json
import pathlib
import re
import sys

BASE = "https://tiles.portolan-sdi.org"
# docs/contracts.md §2: /vector/{tileset ID}/{z}/{x}/{y}.{ext}
TEMPLATE = re.compile(
    re.escape(BASE)
    + r"/vector/(?P<id>[^?#]+)/\{z\}/\{x\}/\{y\}\.(?P<ext>mvt|pbf|png|jpg|jpeg|webp|avif)$"
)
root = pathlib.Path(sys.argv[1])
checked = 0
for path in sorted(root.glob("vector/**/tilejson.json")):
    document = json.loads(path.read_bytes())
    tiles = document.get("tiles")
    if not isinstance(tiles, list) or len(tiles) != 1:
        raise SystemExit(f"{path}: tiles must be a one-element list, got {tiles!r}")
    match = TEMPLATE.fullmatch(tiles[0])
    if match is None:
        raise SystemExit(f"{path}: tiles template is not a contracts §2 route: {tiles[0]!r}")
    expected = str(path.parent.relative_to(root))[len("vector/") :]
    if match.group("id") != expected:
        raise SystemExit(f"{path}: tiles template names {match.group('id')!r}, not {expected!r}")
    for segment in match.group("id").split("/"):
        if segment in ("", ".", ".."):
            raise SystemExit(f"{path}: tileset id has an unsafe segment")
    checked += 1
print(f"    {checked} TileJSON documents point at a contracts §2 route")
PY
	pass
else
	fail "a TileJSON tiles template does not match a contracts §2 route"
fi

# --- start the gateway on a free port --------------------------------------

PORT="$(python3 -c '
import socket

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
')"
log "==> starting the gateway on 127.0.0.1:$PORT"
MANIFEST_PATH="$GATEWAY_MANIFEST" PORT="$PORT" "$GATEWAY_BIN" \
	>"$SITE_DIR/gateway.log" 2>&1 &
GATEWAY_PID=$!

BASE_URL="http://127.0.0.1:$PORT"
ready=0
i=0
while [ "$i" -lt 100 ]; do
	# Any HTTP status at all (a 404 for an unknown key, say) means the
	# server is up and answering; curl reports 000 when it cannot connect.
	code="$(curl -s -o /dev/null -w '%{http_code}' \
		"$BASE_URL/vector/__probe__/0/0/0.mvt" || true)"
	if [ -n "$code" ] && [ "$code" != "000" ]; then
		ready=1
		break
	fi
	i=$((i + 1))
	sleep 0.1
done
if [ "$ready" -ne 1 ]; then
	log "the gateway never came up; its log follows"
	cat "$SITE_DIR/gateway.log"
	exit 1
fi

# --- the tile requests to make, one per line --------------------------------
#
# "tileset_id<TAB>z/x/y<TAB>ext<TAB>content_type", twice per tileset: z0,
# and one deeper tile inside the archive's own bounds.

PLAN="$SITE_DIR/plan.tsv"
python3 - "$GATEWAY_MANIFEST" "$OUT/manifest/full.json" >"$PLAN" <<'PY'
import json
import math
import sys

EXTENSIONS = {"mvt": "mvt", "png": "png", "jpg": "jpg", "webp": "webp", "avif": "avif"}
CONTENT_TYPES = {
    "mvt": "application/vnd.mapbox-vector-tile",
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "avif": "image/avif",
}

gateway = json.loads(open(sys.argv[1], "rb").read())
full = json.loads(open(sys.argv[2], "rb").read())
records = full.get("tilesets", {})

for tileset_id, entry in sorted(gateway.get("vector", {}).items()):
    tile_type = entry.get("t")
    ext = EXTENSIONS.get(tile_type)
    if ext is None:
        continue
    content_type = CONTENT_TYPES[tile_type]
    minzoom, maxzoom = entry.get("z", [0, 0])
    # z0 ALWAYS, and the archive's own minzoom when that is deeper. Below
    # minzoom the tile is simply absent, which contracts.md §4 answers with
    # 204 ("tile absent but coordinates valid"), so z0 is a real check for
    # every archive rather than only for the ones that start at 0.
    rows = [(0, 0, 0)]
    if minzoom > 0:
        rows.append((minzoom, 0, 0))
    # A deeper tile inside the archive's own bounds: the centre of the
    # bounds the archive header declares (gateway.json carries only
    # (u, v, t, z) per contracts.md §3, so the bounds come from full.json),
    # at a zoom the archive actually carries.
    zoom = min(maxzoom, max(minzoom, 6))
    if zoom > 0:
        header = (records.get(tileset_id) or {}).get("header") or {}
        bounds = header.get("bounds")
        lon, lat = 0.0, 0.0
        if isinstance(bounds, list) and len(bounds) == 4:
            lon = (bounds[0] + bounds[2]) / 2
            lat = (bounds[1] + bounds[3]) / 2
        lat = max(-85.05112878, min(85.05112878, lat))
        n = 2**zoom
        x = int((lon + 180.0) / 360.0 * n)
        radians = math.radians(lat)
        y = int(
            (1.0 - math.log(math.tan(radians) + 1.0 / math.cos(radians)) / math.pi) / 2.0 * n
        )
        x = max(0, min(n - 1, x))
        y = max(0, min(n - 1, y))
        rows.append((zoom, x, y))
    for zoom, x, y in rows:
        print(f"{tileset_id}\t{zoom}/{x}/{y}\t{ext}\t{content_type}")
PY

TILESETS="$(python3 -c '
import json
import sys

print(len(json.loads(open(sys.argv[1], "rb").read()).get("vector", {})))
' "$GATEWAY_MANIFEST")"
REQUESTS="$(wc -l <"$PLAN" | tr -d ' ')"
log "==> checking $TILESETS tileset(s), $REQUESTS tile request(s)"

# A catalog that yields no tileset proves nothing: before this, the script
# exited 0 having made one request (the unknown-ID 404) and reported
# success for a run that had tested the contract on nothing at all.
if [ "$TILESETS" -eq 0 ] || [ "$REQUESTS" -eq 0 ]; then
	log ""
	log "catalog '$CATALOG' yielded no tilesets, so there is nothing to check."
	log "Either the catalog name is wrong, or every one of its archives failed"
	log "to probe. The build output above says which."
	exit 1
fi

# --- the per-tile contract --------------------------------------------------

while IFS="$(printf '\t')" read -r tileset_id coords ext content_type; do
	[ -n "$tileset_id" ] || continue
	url="$BASE_URL/vector/$tileset_id/$coords.$ext"
	headers="$SITE_DIR/headers.txt"
	code="$(curl -s -o /dev/null -D "$headers" -w '%{http_code}' "$url")"
	case "$code" in
	200)
		got_type="$(awk 'tolower($1) == "content-type:" { print $2 }' "$headers" | tr -d '\r')"
		if [ "$got_type" != "$content_type" ]; then
			fail "$url: Content-Type is '$got_type', expected '$content_type'"
		else
			pass
		fi
		etag="$(awk 'tolower($1) == "etag:" { print $2 }' "$headers" | tr -d '\r')"
		case "$etag" in
		'"'*'"')
			pass
			;;
		*)
			fail "$url: ETag is not a strong quoted tag: '$etag'"
			;;
		esac
		revalidated="$(curl -s -o /dev/null -w '%{http_code}' \
			-H "If-None-Match: $etag" "$url")"
		if [ "$revalidated" = "304" ]; then
			pass
		else
			fail "$url: revalidation with If-None-Match returned $revalidated, expected 304"
		fi
		;;
	204)
		pass
		;;
	502)
		# contracts.md §4: an upstream read above 8 MiB or a decompressed
		# tile above 4 MiB is refused with 502 and `no-store`. Reported,
		# not failed.
		oversized "$url"
		;;
	*)
		fail "$url: status $code, expected 200, 204 or a contracts §4 502"
		;;
	esac
done <"$PLAN"

# --- an unknown tileset ID is a 404 ----------------------------------------

unknown="$BASE_URL/vector/$CATALOG/__no_such_tileset__/0/0/0.mvt"
code="$(curl -s -o /dev/null -w '%{http_code}' "$unknown")"
if [ "$code" = "404" ]; then
	pass
else
	fail "$unknown: status $code, expected 404"
fi

# --- summary ----------------------------------------------------------------

log ""
log "catalog:   $CATALOG"
log "tilesets:  $TILESETS"
log "checks:    $CHECKS passed"
log "failures:  $FAILURES"
if [ -n "$EXPECT_502" ]; then
	log "over the contracts §4 size limits (502, no-store): $OVERSIZED (expected at most $EXPECT_502)"
else
	log "over the contracts §4 size limits (502, no-store): $OVERSIZED (no limit set; pass --expect-502 $OVERSIZED to pin it)"
fi
if [ "$OVERSIZED" -ne 0 ]; then
	log "  these tiles cannot be served under the §4 limits:$OVERSIZED_LIST"
fi

# The gateway's own structured log is the only place that says WHY a tile
# failed or was refused ("tile exceeds the decompressed size limit",
# "upstream read of N bytes exceeds the ... limit"). Printed whenever there
# is anything to explain, so diagnosing does not need a second run.
if [ "$FAILURES" -ne 0 ] || [ "$OVERSIZED" -ne 0 ]; then
	log ""
	log "last 50 lines of the gateway log:"
	tail -50 "$SITE_DIR/gateway.log" | sed 's/^/  /'
fi

STATUS=0
if [ "$FAILURES" -ne 0 ]; then
	STATUS=1
fi
if [ -n "$EXPECT_502" ] && [ "$OVERSIZED" -gt "$EXPECT_502" ]; then
	log ""
	log "the set of tiles the §4 size limits refuse has GROWN: $OVERSIZED > $EXPECT_502."
	log "A tile that used to be servable no longer is; see the list above."
	STATUS=1
fi
if [ "$STATUS" -ne 0 ]; then
	exit "$STATUS"
fi
log "OK"
