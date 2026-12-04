"""Usage-stats pipeline: aggregate CloudFront standard access logs into the
four published ``stats/`` documents (spec 2026-12-04-usage-stats).

**Source**: gzipped W3C-TSV objects under a log bucket's
``cloudfront-access-logs/`` prefix. Each object's ``#Fields:`` header line
defines the column order for every data line in that object -- parsed, not
hardcoded, since CloudFront may add fields over time.

**HARD PRIVACY RULE (non-negotiable, test-enforced in
tests/test_usagestats.py)**: ``c-ip``, ``x-forwarded-for``,
``cs(User-Agent)``, ``cs(Referer)`` and ``cs(Cookie)`` are never read into
any aggregate, and therefore never appear in any published document. This
holds structurally: ``build_stats_documents`` below never looks those
columns up on a parsed record at all -- there is no redaction step to get
wrong, because the values never enter the aggregation.

Volume is tiny (spec: ~16.7k requests/week, ~1.3 MB gz/week), so this is
plain Python over the full 90-day retained window every night -- no
DuckDB/Athena/Kinesis (decisions doc).

Reading goes through an injected ``s3_client`` (same style as
``publish.py``/``routing_table.py``: a plain ``Any``-typed boto3-shaped
client, never constructed here); publishing reuses ``publish.py``'s own
upload/invalidation machinery so ``stats/`` documents get the exact same
content-type/cache-control (``headers_for_key``) and invalidation-cap
behaviour every other published document gets.
"""

from __future__ import annotations

import gzip
import json
import math
import re
import zlib
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from . import documents as documents_mod
from . import publish as publish_mod
from . import siteio

SCHEMA = 1

#: contracts.md-adjacent default; the log bucket's own prefix (spec "What
#: exists").
DEFAULT_LOG_PREFIX = "cloudfront-access-logs/"

#: Bucket lifecycle expires log objects after 90 days (spec); re-reading
#: the whole retained window nightly is idempotent and self-healing
#: (decisions doc), so this is also the hard cap on how far back any
#: window below ever looks.
RETENTION_DAYS = 90

#: stats/datasets.json keeps at most this many tilesets, ranked by 30-day
#: requests (spec).
TOP_DATASETS = 200

#: stats/datasets.json's catalogs list is capped the same way (review
#: finding 1, defense in depth): ``catalog`` is derived from the tileset
#: id, itself derived from attacker-controlled cs-uri-stem, so even when
#: the known-tileset-ids filter below is not in play the published list
#: must still be bounded.
TOP_CATALOGS = 200

#: Heat-cell binning zoom (spec decisions doc: z6 ≈ 611 km at the equator --
#: wide enough to be privacy-safe, fine enough to look good).
MAP_ZOOM = 6

#: stats/map.json GeoJSON size guard (spec "Open for the implementer").
MAX_MAP_CELLS = 5000

#: CloudFront Standard logging field names (lower-cased for lookup) that
#: must never be read into an aggregate (spec PRIVACY LINE). Listed here
#: only as a self-documenting / test-support constant -- no function in
#: this module looks any of these up on a parsed record.
PRIVATE_LOG_FIELDS = frozenset(
    {"c-ip", "x-forwarded-for", "cs(user-agent)", "cs(referer)", "cs(cookie)"}
)

#: Tile extensions accepted on /vector/* (contracts.md §2: vector archives
#: use .mvt/.pbf; raster PMTiles reuse the same route with image extensions).
_VECTOR_TILE_EXTS = (".mvt", ".pbf", ".png", ".jpg", ".jpeg", ".webp", ".avif")
#: /basemaps/tiles/* only ever serves vector basemap tiles (contracts.md §2).
_BASEMAP_TILE_EXTS = (".mvt", ".pbf")

_DIGITS_RE = re.compile(r"^(0|[1-9][0-9]*)$")

#: A small table of CloudFront edge-location city codes we actually expect
#: to see (spec: "a small embedded table of CloudFront city codes we
#: actually see"). A code not in this table still appears in
#: stats/edges.json, with null coordinates (spec: "unknown codes pass
#: through without coordinates") -- it is never dropped, only un-plotted.
#: ``(city name, latitude, longitude)``; approximate airport coordinates,
#: accurate enough for a zoomed-out dashboard map, not surveyed.
EDGE_CITY_TABLE: dict[str, tuple[str, float, float]] = {
    "AMS": ("Amsterdam", 52.3086, 4.7639),
    "FRA": ("Frankfurt", 50.0379, 8.5622),
    "ZRH": ("Zurich", 47.4581, 8.5551),
    "ATL": ("Atlanta", 33.6407, -84.4277),
    "IAD": ("Washington", 38.9531, -77.4565),
    "SFO": ("San Francisco", 37.6213, -122.3790),
    "LHR": ("London", 51.4700, -0.4543),
    "CDG": ("Paris", 49.0097, 2.5479),
    "WAW": ("Warsaw", 52.1657, 20.9671),
    "YUL": ("Montreal", 45.4706, -73.7408),
    "GRU": ("São Paulo", -23.4356, -46.4731),
    "BOM": ("Mumbai", 19.0896, 72.8656),
    "NRT": ("Tokyo", 35.7720, 140.3929),
    "SYD": ("Sydney", -33.9399, 151.1753),
    "SIN": ("Singapore", 1.3644, 103.9915),
    "DUB": ("Dublin", 53.4213, -6.2701),
    "MXP": ("Milan", 45.6306, 8.7281),
    "ARN": ("Stockholm", 59.6519, 17.9186),
    "MAD": ("Madrid", 40.4983, -3.5676),
    "VIE": ("Vienna", 48.1103, 16.5697),
    "OSL": ("Oslo", 60.1939, 11.1004),
    "CPH": ("Copenhagen", 55.6180, 12.6560),
    "HEL": ("Helsinki", 60.3172, 24.9633),
    "BRU": ("Brussels", 50.9014, 4.4844),
    "DFW": ("Dallas", 32.8998, -97.0403),
    "ORD": ("Chicago", 41.9742, -87.9073),
    "JFK": ("New York", 40.6413, -73.7781),
    "LAX": ("Los Angeles", 33.9416, -118.4085),
    "SEA": ("Seattle", 47.4502, -122.3088),
    "PDX": ("Portland", 45.5898, -122.5951),
    "MIA": ("Miami", 25.7959, -80.2870),
    "YYZ": ("Toronto", 43.6777, -79.6248),
    "ICN": ("Seoul", 37.4602, 126.4407),
    "HKG": ("Hong Kong", 22.3080, 113.9185),
    "KIX": ("Osaka", 34.4347, 135.2441),
    "DEL": ("Delhi", 28.5562, 77.1000),
    "EZE": ("Buenos Aires", -34.8222, -58.5358),
    "SCL": ("Santiago", -33.3930, -70.7858),
    "BOG": ("Bogotá", 4.7016, -74.1469),
    "JNB": ("Johannesburg", -26.1392, 28.2460),
    "CPT": ("Cape Town", -33.9715, 18.6021),
    "TLV": ("Tel Aviv", 32.0114, 34.8867),
    "IST": ("Istanbul", 41.2753, 28.7519),
    "ATH": ("Athens", 37.9364, 23.9445),
    "LIS": ("Lisbon", 38.7813, -9.1359),
    "BCN": ("Barcelona", 41.2974, 2.0833),
    "MUC": ("Munich", 48.3538, 11.7861),
    "DUS": ("Düsseldorf", 51.2895, 6.7668),
    "HAM": ("Hamburg", 53.6304, 9.9882),
    "TXL": ("Berlin", 52.5597, 13.2877),
    "BER": ("Berlin", 52.3667, 13.5033),
    "PRG": ("Prague", 50.1008, 14.2600),
    "BUD": ("Budapest", 47.4298, 19.2611),
    "ZAG": ("Zagreb", 45.7429, 16.0688),
    "OTP": ("Bucharest", 44.5711, 26.0850),
    "SOF": ("Sofia", 42.6967, 23.4114),
}


# ---------------------------------------------------------------------------
# log parsing
# ---------------------------------------------------------------------------


def _parse_fields_line(line: str) -> list[str]:
    """The ordered column names from a CloudFront ``#Fields:`` line."""
    if not line.startswith("#Fields:"):
        raise ValueError("not a '#Fields:' line")
    return line[len("#Fields:") :].strip().split()


def iter_log_records(raw_gzip: bytes) -> Iterator[dict[str, str]]:
    """Decompress one CloudFront standard-log object and yield one
    ``{lowercased field name: value}`` dict per data line, columns taken
    from that object's own ``#Fields:`` header line (never a hardcoded
    position). A data line with the wrong column count, or any line
    before a ``#Fields:`` header has been seen, is skipped rather than
    raising -- one malformed line must never abort the whole run.
    """
    text = gzip.decompress(raw_gzip).decode("utf-8", errors="replace")
    fields: list[str] | None = None
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith("#Fields:"):
            fields = [name.lower() for name in _parse_fields_line(line)]
            continue
        if line.startswith("#"):
            continue
        if fields is None:
            continue
        values = line.split("\t")
        if len(values) != len(fields):
            continue
        yield dict(zip(fields, values, strict=True))


# ---------------------------------------------------------------------------
# tile-path classification (mirrors edge/viewer-request.js's own parsing:
# the trailing {z}/{x}/{y}.{ext} is parsed from the right)
# ---------------------------------------------------------------------------


def _strip_coord_ext(segment: str, exts: Sequence[str]) -> str | None:
    for ext in exts:
        if segment.endswith(ext) and len(segment) > len(ext):
            return segment[: -len(ext)]
    return None


def _valid_coords(zs: str, xs: str, ys: str) -> tuple[int, int, int] | None:
    if not (_DIGITS_RE.match(zs) and _DIGITS_RE.match(xs) and _DIGITS_RE.match(ys)):
        return None
    z, x, y = int(zs), int(xs), int(ys)
    if not (0 <= z <= 30):
        return None
    maximum = 2**z
    if not (0 <= x < maximum and 0 <= y < maximum):
        return None
    return z, x, y


def _parse_vector_path(path: str) -> tuple[str, int, int, int] | None:
    """``(tileset_id, z, x, y)`` for a ``/vector/{id}/{z}/{x}/{y}.{ext}``
    tile request, or ``None`` for anything else (including
    ``tilejson.json``, which is not a tile fetch)."""
    prefix = "/vector/"
    if not path.startswith(prefix):
        return None
    rest = path[len(prefix) :]
    if not rest:
        return None
    segs = rest.split("/")
    if len(segs) < 4:
        return None
    ys = _strip_coord_ext(segs[-1], _VECTOR_TILE_EXTS)
    if ys is None:
        return None
    coords = _valid_coords(segs[-3], segs[-2], ys)
    if coords is None:
        return None
    id_segs = segs[:-3]
    if not id_segs or any(seg == "" for seg in id_segs):
        return None
    z, x, y = coords
    return "/".join(id_segs), z, x, y


def _parse_basemap_path(path: str) -> tuple[str, str, int, int, int] | None:
    """``(set, build, z, x, y)`` for a
    ``/basemaps/tiles/{set}/{build}/{z}/{x}/{y}.{ext}`` tile request."""
    prefix = "/basemaps/tiles/"
    if not path.startswith(prefix):
        return None
    segs = path[len(prefix) :].split("/")
    if len(segs) != 5:
        return None
    set_name, build = segs[0], segs[1]
    if not set_name or not build:
        return None
    ys = _strip_coord_ext(segs[4], _BASEMAP_TILE_EXTS)
    if ys is None:
        return None
    coords = _valid_coords(segs[2], segs[3], ys)
    if coords is None:
        return None
    z, x, y = coords
    return set_name, build, z, x, y


# ---------------------------------------------------------------------------
# z6 cell binning
# ---------------------------------------------------------------------------


def _z6_cell(z: int, x: int, y: int) -> tuple[int, int]:
    """The z6 web-mercator cell a ``(z, x, y)`` tile falls into. For
    ``z > 6`` this folds several fine tiles into one coarser cell
    (``>> (z - 6)``); for ``z < 6`` a single coarse tile is wider than one
    z6 cell, so its top-left z6 cell is used as a representative point
    (an approximation accepted for v1 -- see spec "Open for the
    implementer", cell binning math)."""
    if z == MAP_ZOOM:
        return x, y
    if z > MAP_ZOOM:
        shift = z - MAP_ZOOM
        return x >> shift, y >> shift
    shift = MAP_ZOOM - z
    return x << shift, y << shift


def _cell_lonlat(cx: int, cy: int) -> tuple[float, float]:
    """Center lon/lat of z6 cell ``(cx, cy)`` (standard slippy-map tile
    center formula)."""
    n = 2**MAP_ZOOM
    lon = (cx + 0.5) / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * (cy + 0.5) / n)))
    lat = math.degrees(lat_rad)
    return lon, lat


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------


@dataclass
class _DayStats:
    requests: int = 0
    tile_requests: int = 0
    bytes: int = 0
    hits: int = 0
    errors: int = 0


@dataclass
class _TilesetStats:
    requests: int = 0
    requests_30d: int = 0
    bytes: int = 0
    hits: int = 0
    days: set[str] = field(default_factory=set)


@dataclass
class _CellStats:
    count: int = 0
    tilesets: dict[str, int] = field(default_factory=lambda: defaultdict(int))


def _iso(now: datetime) -> str:
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_int(value: str | None, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except ValueError:
        return default


def _window_totals(daily: Mapping[str, _DayStats], cutoff: date) -> dict[str, Any]:
    requests = tile_requests = total_bytes = hits = errors = 0
    for day_key, stats in daily.items():
        if date.fromisoformat(day_key) < cutoff:
            continue
        requests += stats.requests
        tile_requests += stats.tile_requests
        total_bytes += stats.bytes
        hits += stats.hits
        errors += stats.errors
    return {
        "requests": requests,
        "tile_requests": tile_requests,
        "bytes": total_bytes,
        "cache_hit_rate": round(hits / requests, 4) if requests else 0.0,
        "error_rate": round(errors / requests, 4) if requests else 0.0,
    }


def build_stats_documents(
    records: Iterable[Mapping[str, str]],
    *,
    now: datetime,
    known_tileset_ids: Set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """The four published ``stats/*.json`` documents, built from parsed log
    records (``iter_log_records``' output, in any order -- the result does
    not depend on input order). Pure and deterministic given the same
    ``records``/``now``.

    PRIVACY: only ``date``, ``cs-uri-stem``, ``sc-status``,
    ``sc-bytes``, ``x-edge-result-type`` and ``x-edge-location`` are ever
    read off a record here -- never any of ``PRIVATE_LOG_FIELDS``.

    ``known_tileset_ids`` (review finding 1, MERGE-BLOCKER): ``cs-uri-stem``
    is attacker-controlled, so without this, spraying ~100k distinct
    ``/vector/{id}/...`` URIs grows the in-memory ``tilesets`` dict (and the
    published ``catalogs``/``tilesets`` lists built from it) without bound --
    an OOM risk, and a path for attacker strings to reach published bytes
    and the dashboard (content injection). When given, only ids in this set
    ever get a per-tileset ``tilesets`` dict entry, a ``stats/datasets.json``
    row, or a ``stats/map.json`` cell ``tilesets`` attribution; a request for
    any other id still counts toward the day's/window's ``requests``,
    ``tile_requests`` and ``bytes`` totals (it is still real tile traffic),
    and still bumps its z6 map cell's ``count`` (that cell dict is already
    bounded by grid position, never by id) -- it is only ever not attributed
    to a specific id. ``None`` (the default) disables filtering entirely,
    for callers (direct unit tests, callers with no manifest) that want the
    unfiltered behaviour.
    """
    generated = _iso(now)
    daily: dict[str, _DayStats] = defaultdict(_DayStats)
    tilesets: dict[str, _TilesetStats] = defaultdict(_TilesetStats)
    # Keyed by (kind, cx, cy) so a vector and a basemap cell at the same
    # location never collide.
    cells: dict[tuple[str, int, int], _CellStats] = defaultdict(_CellStats)
    edges: dict[str, int] = defaultdict(int)

    today = now.date()
    cutoff_90 = today - timedelta(days=RETENTION_DAYS - 1)
    cutoff_30 = today - timedelta(days=30 - 1)
    cutoff_7 = today - timedelta(days=7 - 1)

    for record in records:
        date_str = record.get("date")
        if not date_str:
            continue
        try:
            day = date.fromisoformat(date_str)
        except ValueError:
            continue
        if day < cutoff_90 or day > today:
            continue

        path = record.get("cs-uri-stem") or ""
        result_type = record.get("x-edge-result-type") or ""
        nbytes = _safe_int(record.get("sc-bytes"))
        status = _safe_int(record.get("sc-status"))
        is_hit = result_type in ("Hit", "RefreshHit")
        is_error = status >= 500

        day_key = day.isoformat()
        day_stats = daily[day_key]
        day_stats.requests += 1
        day_stats.bytes += nbytes
        if is_hit:
            day_stats.hits += 1
        if is_error:
            day_stats.errors += 1

        vector = _parse_vector_path(path)
        basemap = None if vector is not None else _parse_basemap_path(path)

        if vector is not None:
            tileset_id, z, x, y = vector
            day_stats.tile_requests += 1
            cx, cy = _z6_cell(z, x, y)
            cell = cells[("vector", cx, cy)]
            cell.count += 1
            # Finding 1: an id outside the known set still counts as tile
            # traffic above/below, and still bumps this cell's count, but
            # never gets its own tilesets dict entry or cell attribution --
            # that's the whole fix, both for the OOM risk and for keeping
            # attacker strings out of the published documents.
            is_known_id = known_tileset_ids is None or tileset_id in known_tileset_ids
            if is_known_id:
                ts = tilesets[tileset_id]
                ts.requests += 1
                ts.bytes += nbytes
                if is_hit:
                    ts.hits += 1
                ts.days.add(day_key)
                if day >= cutoff_30:
                    ts.requests_30d += 1
                cell.tilesets[tileset_id] += 1
        elif basemap is not None:
            _set_name, _build, z, x, y = basemap
            day_stats.tile_requests += 1
            cx, cy = _z6_cell(z, x, y)
            cells[("basemap", cx, cy)].count += 1

        edge_location = record.get("x-edge-location") or ""
        prefix3 = edge_location[:3]
        if len(prefix3) == 3 and prefix3.isalpha():
            edges[prefix3.upper()] += 1

    # --- stats/summary.json ---
    totals = _window_totals(daily, cutoff_90)
    windows = {
        "7d": _window_totals(daily, cutoff_7),
        "30d": _window_totals(daily, cutoff_30),
        "90d": totals,
    }
    daily_series = []
    for day_key in sorted(daily):
        stats = daily[day_key]
        daily_series.append(
            {
                "date": day_key,
                "requests": stats.requests,
                "tile_requests": stats.tile_requests,
                "bytes": stats.bytes,
                "cache_hit_rate": round(stats.hits / stats.requests, 4) if stats.requests else 0.0,
                "error_rate": round(stats.errors / stats.requests, 4) if stats.requests else 0.0,
            }
        )
    summary_doc = {
        "schema": SCHEMA,
        "generated": generated,
        "totals": totals,
        "windows": windows,
        "daily": daily_series,
    }

    # --- stats/datasets.json ---
    tileset_entries = [
        {
            "id": tileset_id,
            "requests": ts.requests,
            "requests_30d": ts.requests_30d,
            "days_seen": len(ts.days),
            "bytes": ts.bytes,
            "cache_hit_rate": round(ts.hits / ts.requests, 4) if ts.requests else 0.0,
        }
        for tileset_id, ts in tilesets.items()
    ]
    tileset_entries.sort(key=lambda entry: (-entry["requests_30d"], entry["id"]))
    top_tilesets = tileset_entries[:TOP_DATASETS]

    catalog_totals: dict[str, dict[str, int]] = defaultdict(lambda: {"requests": 0, "bytes": 0})
    for tileset_id, ts in tilesets.items():
        catalog = tileset_id.split("/", 1)[0]
        catalog_totals[catalog]["requests"] += ts.requests
        catalog_totals[catalog]["bytes"] += ts.bytes
    catalog_entries = [
        {"catalog": catalog, "requests": v["requests"], "bytes": v["bytes"]}
        for catalog, v in catalog_totals.items()
    ]
    # Finding 1, defense in depth: capped the same way as TOP_DATASETS
    # above, independent of the known-ids filter (which already bounds
    # this when active) -- highest-requests catalogs first, catalog name
    # breaking ties, same style as the tileset ranking.
    catalog_entries.sort(key=lambda entry: (-entry["requests"], entry["catalog"]))
    catalogs_list = catalog_entries[:TOP_CATALOGS]

    datasets_doc = {
        "schema": SCHEMA,
        "generated": generated,
        "tilesets": top_tilesets,
        "catalogs": catalogs_list,
    }

    # --- stats/map.json ---
    cell_rows = []
    for (kind, cx, cy), cell in cells.items():
        props: dict[str, Any] = {"count": cell.count, "kind": kind}
        if kind == "vector":
            top3 = sorted(cell.tilesets.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
            props["tilesets"] = [tileset_id for tileset_id, _count in top3]
        cell_rows.append((cell.count, kind, cx, cy, props))
    # Highest count first (cap below keeps the biggest cells); ties broken
    # deterministically by (kind, cx, cy).
    cell_rows.sort(key=lambda row: (-row[0], row[1], row[2], row[3]))
    cell_rows = cell_rows[:MAX_MAP_CELLS]
    # Output order itself is independent of count, purely positional, so
    # the document is stable even if two runs cap at a different boundary
    # row with equal counts in a different relative order.
    cell_rows.sort(key=lambda row: (row[1], row[2], row[3]))

    features = []
    for _count, _kind, cx, cy, props in cell_rows:
        lon, lat = _cell_lonlat(cx, cy)
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lon, 5), round(lat, 5)]},
                "properties": props,
            }
        )

    map_doc = {
        "type": "FeatureCollection",
        "schema": SCHEMA,
        "generated": generated,
        "features": features,
    }

    # --- stats/edges.json ---
    edges_doc_entries: dict[str, dict[str, Any]] = {}
    for code, count in edges.items():
        info = EDGE_CITY_TABLE.get(code)
        if info is not None:
            city, lat, lon = info
            edges_doc_entries[code] = {"requests": count, "city": city, "lat": lat, "lon": lon}
        else:
            edges_doc_entries[code] = {"requests": count, "city": None, "lat": None, "lon": None}

    edges_doc = {"schema": SCHEMA, "generated": generated, "edges": edges_doc_entries}

    return {
        "stats/summary.json": summary_doc,
        "stats/datasets.json": datasets_doc,
        "stats/map.json": map_doc,
        "stats/edges.json": edges_doc,
    }


# ---------------------------------------------------------------------------
# S3 reading (injected client -- publish.py/routing_table.py style)
# ---------------------------------------------------------------------------


def read_log_lines(
    s3_client: Any,
    bucket: str,
    *,
    prefix: str = DEFAULT_LOG_PREFIX,
    now: datetime,
    retention_days: int = RETENTION_DAYS,
) -> Iterator[dict[str, str]]:
    """Every parsed log record from gzipped log objects under ``prefix`` in
    ``bucket``, whose ``LastModified`` is within ``retention_days`` of
    ``now``. An object that is not valid gzip, or whose content cannot be
    parsed, is skipped -- one bad object never aborts the whole run."""
    cutoff = now - timedelta(days=retention_days)
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            last_modified = obj.get("LastModified")
            if last_modified is not None and last_modified < cutoff:
                continue
            key = obj["Key"]
            if not key.endswith(".gz"):
                continue
            response = s3_client.get_object(Bucket=bucket, Key=key)
            raw = response["Body"].read()
            try:
                yield from iter_log_records(raw)
            except (OSError, EOFError, zlib.error):
                # A truncated gzip object raises EOFError (incomplete
                # stream) and a mid-stream-corrupted one raises zlib.error
                # (invalid deflate data) -- neither is an OSError, so both
                # used to escape this guard and kill the whole nightly run
                # on one bad log object (finding 2).
                continue


def run_stats(
    s3_client: Any,
    log_bucket: str,
    *,
    now: datetime,
    prefix: str = DEFAULT_LOG_PREFIX,
    retention_days: int = RETENTION_DAYS,
    known_tileset_ids: Set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Read ``log_bucket``'s retained log objects and build the four
    ``stats/*.json`` documents (the module's whole pipeline, end to end).
    ``known_tileset_ids`` is forwarded to ``build_stats_documents`` -- see
    its docstring (review finding 1)."""
    records = read_log_lines(
        s3_client, log_bucket, prefix=prefix, now=now, retention_days=retention_days
    )
    return build_stats_documents(records, now=now, known_tileset_ids=known_tileset_ids)


# ---------------------------------------------------------------------------
# publishing (reuses publish.py's own upload/invalidation machinery)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StatsPublishResult:
    uploaded: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    invalidation_paths: list[str] = field(default_factory=list)
    invalidation_created: bool = False
    invalidation_skipped_cap: bool = False


def publish_stats_documents(
    s3_client: Any,
    bucket: str,
    documents: Mapping[str, Mapping[str, Any]],
    *,
    cloudfront_client: Any | None = None,
    distribution_id: str | None = None,
    now: datetime,
) -> StatsPublishResult:
    """Upload the ``stats/*.json`` documents and, when ``distribution_id``
    is given, invalidate ``/stats/*`` through the same monthly-cap counter
    ``publish.run_publish`` uses (``manifest/invalidations.json``) -- a
    stats-triggered invalidation counts against the same budget as an
    ordinary site publish's.

    Each document goes through ``publish.upload_object`` (so it gets the
    exact same ``headers_for_key``-derived content-type/cache-control as
    every other published document) after a ``documents.MAX_DOCUMENT_BYTES``
    size guard, mirroring ``documents._write_bounded``: a document over the
    limit is skipped with a warning rather than uploaded or allowed to
    abort the run.
    """
    uploaded: list[str] = []
    warnings: list[str] = []
    for key in sorted(documents):
        body = siteio.json_body(documents[key])
        encoded = body.encode("utf-8")
        if len(encoded) > documents_mod.MAX_DOCUMENT_BYTES:
            warnings.append(
                f"{key} not written: {len(encoded)} bytes exceeds the "
                f"{documents_mod.MAX_DOCUMENT_BYTES}-byte per-document limit"
            )
            continue
        digest = publish_mod.sha256_of_bytes(encoded)
        publish_mod.upload_object(s3_client, bucket, key, encoded, digest)
        uploaded.append(key)

    invalidation_paths: list[str] = []
    invalidation_created = False
    invalidation_skipped_cap = False
    if uploaded:
        invalidation_paths = publish_mod.compute_invalidation_paths(uploaded)
        if distribution_id and cloudfront_client is not None:
            counter = publish_mod.read_invalidation_counter(s3_client, bucket)
            allowed, new_total, month = publish_mod.plan_invalidation(
                invalidation_paths, counter, now=now
            )
            if allowed:
                publish_mod.create_invalidation(
                    cloudfront_client, distribution_id, invalidation_paths
                )
                counter_body = json.dumps(
                    {"schema": 1, "month": month, "count": new_total}
                ).encode()
                publish_mod.upload_object(
                    s3_client,
                    bucket,
                    publish_mod.INVALIDATIONS_KEY,
                    counter_body,
                    publish_mod.sha256_of_bytes(counter_body),
                )
                invalidation_created = True
            else:
                invalidation_skipped_cap = True

    return StatsPublishResult(
        uploaded=uploaded,
        warnings=warnings,
        invalidation_paths=invalidation_paths,
        invalidation_created=invalidation_created,
        invalidation_skipped_cap=invalidation_skipped_cap,
    )
