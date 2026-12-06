#!/usr/bin/env bash
#
# Task 17: runs the OGC ets-ogcapi-tiles10 conformance test suite against
# the three fixed collections in scripts/ogc-ets/*.xml, against the LIVE
# site. There is no local JRE on the machines this is normally authored
# on, so this script is CI-only by construction (.github/workflows/ogc-ets.yml
# installs Temurin 17 first) -- the only local verification available is
# `bash -n`, `shellcheck`, and the download/checksum logic itself, which
# this file's own offline test (scripts/tests/test-ogc-ets-step.sh) covers
# with a fake `curl` and a fake `java` on PATH.
#
# What this does, in order:
#   1. Downloads org.opengis.cite:ets-ogcapi-tiles10:1.2 (the "aio" --
#      all-in-one -- classifier) from Maven Central and verifies its
#      SHA-256 against ETS_JAR_SHA256 below BEFORE anything else touches
#      the downloaded bytes. A mismatch is a hard failure: the JAR is
#      never run.
#   2. Runs `java -jar <jar> -o <outdir> <props>` once per property file
#      in scripts/ogc-ets/ (exactly three -- any other count is itself a
#      failure, since this task's brief fixes the collection count),
#      following the command-line form documented in
#      opengeospatial/ets-ogcapi-tiles10's own
#      src/site/asciidoc/how-to-run-the-tests.adoc (verified 2026-12-05).
#   3. Parses each run's testng-results.xml with python3 (stdlib only)
#      and prints a pass/fail/skip table.
#   4. Fails (nonzero exit) if ANY run either exits nonzero itself, OR
#      produces a testng-results.xml with failed="N" for N>0, OR produces
#      no testng-results.xml at all. continue-on-error is never used
#      anywhere in the calling workflow for this reason: an ETS
#      regression against the live site must be a red nightly, not a
#      silently-ignored one.
#
# Usage: scripts/ogc-ets.sh --out DIR
#
# Requires: curl, java, python3 (stdlib only). bash 3.2 compatible and
# clean under shellcheck. Read-only GETs against the live site (via the
# ETS itself) and against Maven Central; no AWS credentials of any kind
# are used or needed.
#
# TEST-ONLY ESCAPE HATCH, read below as ETS_JAR_SHA256: OGC_ETS_TEST_JAR_SHA256_OVERRIDE.
# Exists SOLELY for scripts/tests/test-ogc-ets-step.sh's offline functional
# coverage of the "checksum matches, now run every collection" path --
# computing a file whose real SHA-256 equals the pinned constant below is
# not something a test can do, so the test substitutes its own expected
# value for a fixture it controls instead.
#
# UNREACHABLE FROM THE REAL WORKFLOW -- verified, not just asserted (task
# 17 review round 1): .github/workflows/ogc-ets.yml's one run: step that
# calls this script has no env: block at all; the job's only env: block
# (the separate "Job summary" step) sets an unrelated variable
# (ETS_EXIT_CODE); workflow_dispatch: {} declares no inputs:; and GitHub
# Actions never auto-injects repository/organization vars/secrets into a
# step's process environment without an explicit env:/with: mapping, none
# of which exists here. A repo variable or secret named
# OGC_ETS_TEST_JAR_SHA256_OVERRIDE therefore cannot reach this script
# through ogc-ets.yml as shipped -- production always checks against the
# hardcoded ETS_JAR_SHA256_PINNED constant below. (Review round 1, Minor:
# a wrapper/shim that let the test override the checksum from OUTSIDE this
# file -- e.g. a fake sha256sum-like tool on PATH -- was considered and
# rejected: sha256_of() below calls python3's hashlib inline, and python3
# is also used elsewhere in this script for unrelated XML parsing, so
# shimming it would mean faking an interpreter this script depends on
# throughout, which is materially uglier than one clearly-documented,
# proven-unreachable env var.)

set -euo pipefail

ETS_GROUP_PATH="org/opengis/cite"
ETS_ARTIFACT="ets-ogcapi-tiles10"
ETS_VERSION="1.2"
ETS_CLASSIFIER="aio"
ETS_JAR_URL="https://repo1.maven.org/maven2/${ETS_GROUP_PATH}/${ETS_ARTIFACT}/${ETS_VERSION}/${ETS_ARTIFACT}-${ETS_VERSION}-${ETS_CLASSIFIER}.jar"

# Pinned 2026-12-06 by downloading this exact JAR and computing its
# SHA-256 directly (recorded here and in
# .superpowers/sdd/2026-12-05-phase-2-compat-layer/task-17-report.md);
# cross-checked against Maven Central's own published .sha1 for the same
# artifact, which matched. Fetching the published
# ets-ogcapi-tiles10-1.2-aio.jar.sha1 alone is not a substitute for this:
# that file is SHA-1, not SHA-256, and this script pins SHA-256.
ETS_JAR_SHA256_PINNED="037d7ad1056e46426250100fda25ee01b225f2f569bea749fb8ffbe9cd9c5251"
ETS_JAR_SHA256="${OGC_ETS_TEST_JAR_SHA256_OVERRIDE:-$ETS_JAR_SHA256_PINNED}"

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROPS_DIR="$REPO_ROOT/scripts/ogc-ets"

OUT_DIR=""

usage() {
	cat <<'EOF'
Usage: scripts/ogc-ets.sh --out DIR

Downloads the pinned ets-ogcapi-tiles10 "aio" JAR from Maven Central,
verifies its SHA-256, then runs it once per property file in
scripts/ogc-ets/*.xml (exactly three), writing each run's TEAM Engine
output under DIR/<collection>/. Exits nonzero if any run exits nonzero,
produces a FAIL in its testng-results.xml, or produces no
testng-results.xml at all.
EOF
}

while [ "$#" -gt 0 ]; do
	case "$1" in
	--out)
		if [ "$#" -lt 2 ]; then
			printf '%s\n' "--out needs a directory" >&2
			exit 2
		fi
		OUT_DIR="$2"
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

if [ -z "$OUT_DIR" ]; then
	printf '%s\n' "--out DIR is required" >&2
	usage >&2
	exit 2
fi

for tool in curl java python3; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		printf '%s\n' "$tool is required but not installed" >&2
		exit 2
	fi
done

mkdir -p "$OUT_DIR"

# --- small helpers -----------------------------------------------------------

log() { printf '%s\n' "$*"; }

# Portable SHA-256 of one file, stdlib-only (same approach as
# scripts/phase2-check.sh's sha256_of()) -- works identically on the
# ubuntu-latest runner and on a developer's macOS machine, never relying
# on sha256sum (not present on macOS by default) or shasum (not on every
# Linux distribution) existing.
sha256_of() {
	python3 -I -c '
import hashlib
import sys

with open(sys.argv[1], "rb") as fh:
	print(hashlib.sha256(fh.read()).hexdigest())
' "$1"
}

# --- 1. download + verify the JAR before anything else touches it -----------

JAR_PATH="$OUT_DIR/${ETS_ARTIFACT}-${ETS_VERSION}-${ETS_CLASSIFIER}.jar"

log "==> downloading $ETS_JAR_URL"
if ! curl -fsSL -o "$JAR_PATH" "$ETS_JAR_URL"; then
	printf '%s\n' "FAIL: could not download $ETS_JAR_URL" >&2
	exit 1
fi

ACTUAL_SHA256="$(sha256_of "$JAR_PATH")"
log "    expected sha256: $ETS_JAR_SHA256"
log "    actual sha256:   $ACTUAL_SHA256"
if [ "$ACTUAL_SHA256" != "$ETS_JAR_SHA256" ]; then
	printf '%s\n' "FAIL: SHA-256 mismatch for $JAR_PATH -- the downloaded JAR does not match the pinned checksum. Refusing to run it." >&2
	rm -f "$JAR_PATH"
	exit 1
fi
log "    checksum OK"

# --- 2. exactly three property files -----------------------------------------
#
# A plain indexed array (bash 3.2 has had these since 2.0; only
# associative arrays, mapfile/readarray, and a handful of other
# bash-4-isms are off limits here) -- never a newline-joined string or an
# intermediate file, so there is nothing for a stray blank line or an
# unusual filename to trip up.

PROP_LIST=()
for f in "$PROPS_DIR"/*.xml; do
	[ -e "$f" ] || continue
	PROP_LIST+=("$f")
done
PROP_COUNT=${#PROP_LIST[@]}

if [ "$PROP_COUNT" -ne 3 ]; then
	printf '%s\n' "FAIL: expected exactly 3 property files in $PROPS_DIR, found $PROP_COUNT" >&2
	exit 1
fi

# --- 3 + 4. run each, parse testng-results.xml, track failures --------------

FAILURES=0
SUMMARY_ROWS=()

parse_testng_results() {
	# $1 = path to testng-results.xml. Prints "<passed> <failed> <skipped> <total>"
	# on success, or "PARSE_ERROR <message>" if the file is missing or
	# unparseable.
	python3 -I -c '
import sys
import xml.etree.ElementTree as ET

path = sys.argv[1]
try:
	root = ET.parse(path).getroot()
except (OSError, ET.ParseError) as exc:
	print(f"PARSE_ERROR {exc}")
	sys.exit(0)

def attr_int(name):
	value = root.get(name)
	if value is None:
		return None
	try:
		return int(value)
	except ValueError:
		return None

passed = attr_int("passed")
failed = attr_int("failed")
skipped = attr_int("skipped")
total = attr_int("total")

if failed is None:
	# Fall back to counting <test-method status="FAIL"> elements directly
	# -- a defensive path in case a future ETS release stops writing the
	# summary attributes on <testng-results> itself.
	methods = root.findall(".//test-method")
	failed = sum(1 for m in methods if m.get("status") == "FAIL")
	if passed is None:
		passed = sum(1 for m in methods if m.get("status") == "PASS")
	if skipped is None:
		skipped = sum(1 for m in methods if m.get("status") == "SKIP")
	if total is None:
		total = len(methods)

passed = passed or 0
skipped = skipped or 0
if total is None:
	total = passed + failed + skipped

print(f"{passed} {failed} {skipped} {total}")
' "$1"
}

run_one_collection() {
	# $1 = property file path. Returns 0 if this collection's run is
	# clean, 1 otherwise (ETS process failure, a reported FAIL, or no
	# testng-results.xml at all). Always appends one row to SUMMARY_ROWS.
	props="$1"
	slug="$(basename "$props" .xml)"
	outdir="$OUT_DIR/$slug"
	mkdir -p "$outdir"

	log ""
	log "==> $slug: java -jar $JAR_PATH -o $outdir $props"
	set +e
	java -jar "$JAR_PATH" -o "$outdir" "$props" >"$outdir/ets-stdout.log" 2>&1
	ets_exit=$?
	set -e
	log "    ETS exit code: $ets_exit"

	results_file="$(find "$outdir" -type f -name 'testng-results.xml' 2>/dev/null | sort | head -1)"
	if [ -z "$results_file" ]; then
		printf '%s\n' "FAIL: $slug produced no testng-results.xml under $outdir (see $outdir/ets-stdout.log)" >&2
		SUMMARY_ROWS+=("$slug|$ets_exit|-|-|-|-|FAIL (no testng-results.xml)")
		return 1
	fi

	parsed="$(parse_testng_results "$results_file")"
	case "$parsed" in
	PARSE_ERROR*)
		printf '%s\n' "FAIL: $slug: could not parse $results_file: ${parsed#PARSE_ERROR }" >&2
		SUMMARY_ROWS+=("$slug|$ets_exit|-|-|-|-|FAIL (unparseable testng-results.xml)")
		return 1
		;;
	esac

	passed="$(printf '%s' "$parsed" | cut -d' ' -f1)"
	failed="$(printf '%s' "$parsed" | cut -d' ' -f2)"
	skipped="$(printf '%s' "$parsed" | cut -d' ' -f3)"
	total="$(printf '%s' "$parsed" | cut -d' ' -f4)"

	collection_bad=0
	if [ "$ets_exit" -ne 0 ]; then
		printf '%s\n' "FAIL: $slug: ETS process exited $ets_exit" >&2
		collection_bad=1
	fi
	if [ "$failed" -gt 0 ]; then
		printf '%s\n' "FAIL: $slug: testng-results.xml reports $failed failed test(s)" >&2
		collection_bad=1
	fi
	# Review round 1, Important: a well-formed <testng-results> root with
	# no attributes and no <test-method> children (e.g. the ETS crashes
	# mid-write but still exits 0) parses to failed=0/passed=0/total=0 --
	# no evidence anything ran at all. Zero tests is never a pass: both
	# the attribute path and the <test-method>-counting fallback inside
	# parse_testng_results() funnel through this same $total, so one
	# check here covers both.
	if [ "$total" -eq 0 ]; then
		printf '%s\n' "FAIL: $slug: testng-results.xml reports 0 total tests -- no evidence any test ran" >&2
		collection_bad=1
	fi

	if [ "$collection_bad" -eq 1 ]; then
		SUMMARY_ROWS+=("$slug|$ets_exit|$passed|$failed|$skipped|$total|FAIL")
		return 1
	fi

	SUMMARY_ROWS+=("$slug|$ets_exit|$passed|$failed|$skipped|$total|OK")
	return 0
}

for props in "${PROP_LIST[@]}"; do
	if ! run_one_collection "$props"; then
		FAILURES=$((FAILURES + 1))
	fi
done

# --- summary table ------------------------------------------------------------

log ""
log "collection | ets_exit | passed | failed | skipped | total | result"
log "-----------|----------|--------|--------|---------|-------|-------"
for row in "${SUMMARY_ROWS[@]}"; do
	slug="${row%%|*}"
	rest="${row#*|}"
	ets_exit="${rest%%|*}"
	rest="${rest#*|}"
	passed="${rest%%|*}"
	rest="${rest#*|}"
	failed="${rest%%|*}"
	rest="${rest#*|}"
	skipped="${rest%%|*}"
	rest="${rest#*|}"
	total="${rest%%|*}"
	result="${rest#*|}"
	log "$slug | $ets_exit | $passed | $failed | $skipped | $total | $result"
done

log ""
log "failures: $FAILURES (of $PROP_COUNT collections)"

if [ "$FAILURES" -ne 0 ]; then
	exit 1
fi
log "OK"
