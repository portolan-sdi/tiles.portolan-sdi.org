"""Unit tests for basemaps.py: S3 listing parsing/pagination, release
selection and validation, the `single`/`releases` resolution rules (build
identifiers, gateway keys, TileJSON shape, failed-probe carry-forward,
previous-build re-verification every run with a 7-day grace window) and
loading sources/basemaps.yaml (task 8; docs/contracts.md §2, §3, §6, §8).

No real network access (global-constraints.md): every test below builds its
own in-memory archive and transport, or feeds bytes straight to the parser.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jsonschema
import pytest
from _pmtiles_fixtures import build_archive
from pmtiles.tile import TileType
from test_probe import make_client, make_range_server

from portolan_tiles_sync.basemaps import (
    PUBLIC_BASE,
    BasemapsConfig,
    ReleasesSetConfig,
    SingleSetConfig,
    fetch_releases,
    gateway_entries_for,
    load_basemaps_config,
    normalize_previous_entry,
    parse_release_listing,
    resolve_basemaps,
    resolve_releases,
    resolve_single,
    sorted_releases_desc,
    tilejson_for_single,
    tilejson_from_entry,
    valid_releases,
)
from portolan_tiles_sync.probe import Limiter

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).parent.parent.parent
SOURCES_YAML = REPO_ROOT / "sources" / "basemaps.yaml"
SCHEMA_PATH = REPO_ROOT / "schema" / "sources-basemaps.schema.json"
LISTING_XML = (FIXTURES / "overture-listing-sample.xml").read_bytes()

NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()

PROTOMAPS_URL = "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/protomaps/openstreetmap/v4.pmtiles"


def single_cfg(**overrides) -> SingleSetConfig:
    defaults = dict(
        name="protomaps",
        href="https://data.source.coop/protomaps/openstreetmap/v4.pmtiles",
        read_url=PROTOMAPS_URL,
        license="ODbL",
        attribution="© OpenStreetMap contributors, Protomaps",
        flavors=("light", "dark", "white", "grayscale", "black"),
    )
    defaults.update(overrides)
    return SingleSetConfig(**defaults)


def releases_cfg(**overrides) -> ReleasesSetConfig:
    defaults = dict(
        name="overture",
        listing_url=(
            "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/"
            "?list-type=2&prefix=tiles/&delimiter=/"
        ),
        url_template=(
            "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/"
            "tiles/{release}/{theme}.pmtiles"
        ),
        themes=("base", "buildings", "divisions", "transportation", "places", "addresses"),
        license=None,
        attribution="© OpenStreetMap contributors, Overture Maps Foundation",
    )
    defaults.update(overrides)
    return ReleasesSetConfig(**defaults)


def header_fixture(**overrides) -> dict:
    header = {
        "tile_type": "mvt",
        "tile_compression": "gzip",
        "minzoom": 0,
        "maxzoom": 10,
        "bounds": [-180, -85, 180, 85],
        "center": [0, 0, 2],
    }
    header.update(overrides)
    return header


def full_entry_fixture(**overrides) -> dict:
    """A minimal, schema-shaped full.json basemap entry (flat ``previous_*``
    fields), for tests that hand-construct a "previous run's" record."""
    entry = {
        "build": "aaaa11112222",
        "read_url": PROTOMAPS_URL,
        "version": "aaaa11112222",
        "header": header_fixture(),
        "vector_layers": [],
        "attribution": "© OpenStreetMap contributors, Protomaps",
        "license": "ODbL",
        "styles": [],
        "previous_build": None,
        "previous_read_url": None,
        "previous_version": None,
        "previous_header": None,
        "previous_last_probed": None,
        "previous_last_ok": None,
    }
    entry.update(overrides)
    return entry


# --- sources/basemaps.yaml ---------------------------------------------------


def test_sources_basemaps_yaml_matches_its_schema():
    import yaml

    document = yaml.safe_load(SOURCES_YAML.read_text())
    schema = json.loads(SCHEMA_PATH.read_text())
    jsonschema.validate(document, schema)


def test_load_basemaps_config_reads_protomaps():
    config = load_basemaps_config(SOURCES_YAML)
    assert isinstance(config, BasemapsConfig)
    assert [s.name for s in config.single] == ["protomaps"]
    protomaps = config.single[0]
    assert protomaps.href == "https://data.source.coop/protomaps/openstreetmap/v4.pmtiles"
    assert protomaps.read_url == PROTOMAPS_URL
    assert protomaps.license == "ODbL"
    assert protomaps.attribution == "© OpenStreetMap contributors, Protomaps"
    assert protomaps.flavors == ("light", "dark", "white", "grayscale", "black")


def test_load_basemaps_config_tolerates_no_releases_set():
    """`sources/basemaps.yaml` has published no `kind: releases` set since
    the Overture styles were withdrawn (issue #63). The release-discovery
    machinery is kept -- #63's replacement will want it -- so what the live
    config must prove is only that an empty `releases` tuple is a normal
    state, not a missing-config error. The machinery itself is exercised
    against `releases_cfg()` fixtures throughout this module."""
    config = load_basemaps_config(SOURCES_YAML)
    assert config.releases == ()


# --- S3 listing parsing -------------------------------------------------------


def test_parse_release_listing_extracts_common_prefixes_as_release_strings():
    releases = parse_release_listing(LISTING_XML, prefix="tiles/")
    assert releases == ["2026-09-23.1", "2026-10-21.0", "2026-11-18.0"]


def test_parse_release_listing_ignores_the_echoed_query_prefix():
    # The top-level <Prefix>tiles/</Prefix> echoes the request; it must never
    # be mistaken for a release.
    releases = parse_release_listing(LISTING_XML, prefix="tiles/")
    assert "" not in releases


def test_parse_release_listing_rejects_a_billion_laughs_payload():
    bomb = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
]>
<ListBucketResult><CommonPrefixes><Prefix>&lol2;</Prefix></CommonPrefixes></ListBucketResult>
"""
    with pytest.raises((ValueError, SyntaxError)):
        parse_release_listing(bomb, prefix="tiles/")


def _listing_xml(*, releases: list[str], is_truncated: bool, next_token: str | None) -> bytes:
    prefixes = "".join(
        f"<CommonPrefixes><Prefix>tiles/{r}/</Prefix></CommonPrefixes>" for r in releases
    )
    token_xml = f"<NextContinuationToken>{next_token}</NextContinuationToken>" if next_token else ""
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f"<ListBucketResult><Prefix>tiles/</Prefix>"
        f"<IsTruncated>{'true' if is_truncated else 'false'}</IsTruncated>"
        f"{prefixes}{token_xml}</ListBucketResult>"
    ).encode()


# --- S3 listing pagination -----------------------------------------------------


def test_fetch_releases_follows_next_continuation_token_across_two_pages():
    page1 = _listing_xml(releases=["2026-09-23.1"], is_truncated=True, next_token="tok1")
    page2 = _listing_xml(releases=["2026-11-18.0"], is_truncated=False, next_token=None)
    requests_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        if "continuation-token=tok1" in str(request.url):
            return httpx.Response(200, content=page2)
        return httpx.Response(200, content=page1)

    client = make_client(handler)
    listing_url = "https://example.com/bucket/?list-type=2&prefix=tiles/&delimiter=/"

    async def run():
        async with client:
            return await fetch_releases(client, listing_url, limiter=Limiter())

    releases, warnings = asyncio.run(run())
    assert sorted(releases) == ["2026-09-23.1", "2026-11-18.0"]
    assert warnings == []
    assert len(requests_seen) == 2


def test_fetch_releases_stops_after_the_page_cap_with_a_warning():
    always_truncated = _listing_xml(releases=["2026-01-01.0"], is_truncated=True, next_token="more")
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(200, content=always_truncated)

    client = make_client(handler)
    listing_url = "https://example.com/bucket/?list-type=2&prefix=tiles/&delimiter=/"

    async def run():
        async with client:
            return await fetch_releases(client, listing_url, limiter=Limiter())

    releases, warnings = asyncio.run(run())
    assert attempts["n"] == 10
    assert any("10 pages" in w or "still truncated" in w for w in warnings)
    # Still returns whatever was seen on the pages fetched, rather than
    # nothing.
    assert releases == ["2026-01-01.0"] * 10


# --- release string validation -------------------------------------------------


def test_valid_releases_drops_unsafe_entries_with_a_warning():
    releases, warnings = valid_releases(["2026-11-18.0", "../../etc/passwd", "ok_release-1.2"])
    assert releases == ["2026-11-18.0", "ok_release-1.2"]
    assert len(warnings) == 1
    assert "../../etc/passwd" in warnings[0]


def test_valid_releases_accepts_every_character_in_the_allowed_set():
    releases, warnings = valid_releases(["A-Za-z0-9._~-"])
    assert releases == ["A-Za-z0-9._~-"]
    assert warnings == []


# --- release selection ---------------------------------------------------------


def test_sorted_releases_desc_orders_by_date_then_numeric_sequence():
    releases = ["2026-09-23.1", "2026-11-18.0", "2026-10-21.0", "2026-11-18.10", "2026-11-18.2"]
    assert sorted_releases_desc(releases) == [
        "2026-11-18.10",
        "2026-11-18.2",
        "2026-11-18.0",
        "2026-10-21.0",
        "2026-09-23.1",
    ]


# --- resolve_single: success ---------------------------------------------------


def test_resolve_single_success_build_is_the_version_token():
    archive = build_archive(
        tile_type=TileType.MVT,
        metadata={"vector_layers": [{"id": "roads", "fields": {}, "minzoom": 0, "maxzoom": 5}]},
    )
    client = make_client(make_range_server(archive))
    cfg = single_cfg()

    async def run():
        async with client:
            return await resolve_single(
                cfg, previous=None, client=client, limiter=Limiter(), now_iso=NOW_ISO, styles=[]
            )

    entry, gateway_entries, warnings = asyncio.run(run())
    assert warnings == []
    assert entry is not None
    from portolan_tiles_sync import pmtiles as pmtiles_mod

    expected_version = pmtiles_mod.version_token(archive)
    assert entry["build"] == expected_version
    assert entry["version"] == expected_version
    assert entry["read_url"] == PROTOMAPS_URL
    assert entry["attribution"] == "© OpenStreetMap contributors, Protomaps"
    assert entry["license"] == "ODbL"
    assert entry["styles"] == []
    assert entry["previous_build"] is None
    assert entry["previous_read_url"] is None
    assert entry["vector_layers"] == [{"id": "roads", "fields": {}, "minzoom": 0, "maxzoom": 5}]

    tilejson = tilejson_for_single(cfg, entry)
    assert tilejson["vector_layers"] == entry["vector_layers"]
    assert tilejson["portolan:source"] == cfg.href
    assert tilejson["portolan:version"] == expected_version

    gateway_key = f"protomaps/{expected_version}"
    assert set(gateway_entries) == {gateway_key}
    assert gateway_entries[gateway_key]["u"] == PROTOMAPS_URL
    assert gateway_entries[gateway_key]["v"] == expected_version
    assert gateway_entries[gateway_key]["t"] == "mvt"


# --- resolve_single: failed probe ----------------------------------------------


def test_resolve_single_failed_probe_first_run_is_absent_with_warning():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    client = make_client(handler)
    cfg = single_cfg()

    async def run():
        async with client:
            return await resolve_single(
                cfg, previous=None, client=client, limiter=Limiter(), now_iso=NOW_ISO, styles=[]
            )

    entry, gateway_entries, warnings = asyncio.run(run())
    assert entry is None
    assert gateway_entries == {}
    assert len(warnings) == 1
    assert "protomaps" in warnings[0]


def test_resolve_single_header_zoom_range_outside_0_30_is_an_ordinary_probe_failure():
    # Review C2: the freshly-probed basemap path must bound the zoom range
    # the same way as the registry tileset path (both now share
    # pmtiles.parse_header's bound), so a hostile header byte never writes
    # an entry normalize_previous_entry would have to drop next run.
    archive = bytearray(build_archive(tile_type=TileType.MVT))
    archive[100] = 0
    archive[101] = 31
    client = make_client(make_range_server(bytes(archive)))
    cfg = single_cfg()

    async def run():
        async with client:
            return await resolve_single(
                cfg, previous=None, client=client, limiter=Limiter(), now_iso=NOW_ISO, styles=[]
            )

    entry, gateway_entries, warnings = asyncio.run(run())
    assert entry is None
    assert gateway_entries == {}
    assert len(warnings) == 1
    assert "protomaps" in warnings[0]


def test_resolve_single_failed_probe_keeps_previous_build():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    client = make_client(handler)
    cfg = single_cfg()
    previous = full_entry_fixture(styles=["protomaps-light"])

    async def run():
        async with client:
            return await resolve_single(
                cfg,
                previous=previous,
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                styles=["protomaps-light"],
            )

    entry, gateway_entries, warnings = asyncio.run(run())
    assert entry == previous
    assert set(gateway_entries) == {"protomaps/aaaa11112222"}
    assert len(warnings) == 1


def test_resolve_single_version_change_drops_the_old_build():
    # The single URL now serves different bytes: the old build can never be
    # re-probed as itself from that same URL, so there is no previous_build.
    archive = build_archive(tile_type=TileType.MVT)
    client = make_client(make_range_server(archive))
    cfg = single_cfg()
    previous = full_entry_fixture()

    async def run():
        async with client:
            return await resolve_single(
                cfg, previous=previous, client=client, limiter=Limiter(), now_iso=NOW_ISO, styles=[]
            )

    entry, gateway_entries, warnings = asyncio.run(run())
    assert entry["build"] != "aaaa11112222"
    assert entry["previous_build"] is None
    assert len(gateway_entries) == 1
    assert any("build changed" in w for w in warnings)


# --- resolve_releases: release selection + success -----------------------------


def _archive_for_theme(theme: str) -> bytes:
    return build_archive(
        tile_type=TileType.MVT,
        metadata={"vector_layers": [{"id": theme, "fields": {}, "minzoom": 0, "maxzoom": 10}]},
    )


def _releases_server(*, good_release: str, themes: tuple[str, ...]):
    """A transport that serves ``good_release``'s archives for every theme and
    404s every other release (simulating an incomplete/retired release)."""
    archives = {theme: _archive_for_theme(theme) for theme in themes}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if f"/tiles/{good_release}/" in url:
            for theme, archive in archives.items():
                if url.endswith(f"/{theme}.pmtiles"):
                    return make_range_server(archive)(request)
        return httpx.Response(404)

    return handler


def test_resolve_releases_selects_the_newest_fully_probing_release():
    cfg = releases_cfg()
    client = make_client(_releases_server(good_release="2026-11-18.0", themes=cfg.themes))

    async def run():
        async with client:
            return await resolve_releases(
                cfg,
                previous_by_theme={theme: None for theme in cfg.themes},
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                listing_xml=LISTING_XML,
                style_refs={},
            )

    full_entries, gateway_entries, warnings = asyncio.run(run())
    assert set(full_entries) == {f"overture-{theme}" for theme in cfg.themes}
    for theme in cfg.themes:
        entry = full_entries[f"overture-{theme}"]
        assert entry["build"] == "2026-11-18.0"
        assert entry["attribution"] == "© OpenStreetMap contributors, Overture Maps Foundation"
        assert entry["license"] is None
        gw_key = f"overture-{theme}/2026-11-18.0"
        assert gw_key in gateway_entries[f"overture-{theme}"]


def test_resolve_releases_falls_back_when_the_newest_release_is_incomplete():
    cfg = releases_cfg()
    # The newest listed release (2026-11-18.0) now 404s for every theme (as if
    # retired); only the older 2026-10-21.0 still probes completely.
    client = make_client(_releases_server(good_release="2026-10-21.0", themes=cfg.themes))

    async def run():
        async with client:
            return await resolve_releases(
                cfg,
                previous_by_theme={theme: None for theme in cfg.themes},
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                listing_xml=LISTING_XML,
                style_refs={},
            )

    full_entries, gateway_entries, warnings = asyncio.run(run())
    for theme in cfg.themes:
        assert full_entries[f"overture-{theme}"]["build"] == "2026-10-21.0"
    assert any("incomplete" in w for w in warnings)


def _listing_xml_for(*releases: str) -> bytes:
    prefixes = "".join(
        f"<CommonPrefixes><Prefix>tiles/{r}/</Prefix></CommonPrefixes>" for r in releases
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        "<Name>overturemaps-extras-us-west-2</Name><Prefix>tiles/</Prefix>"
        "<KeyCount>0</KeyCount><MaxKeys>1000</MaxKeys><Delimiter>/</Delimiter>"
        f"<IsTruncated>false</IsTruncated>{prefixes}</ListBucketResult>"
    ).encode()


def test_resolve_releases_never_probes_past_max_release_candidates():
    # Review I1: 7 listed releases, newest 5 all incomplete, but the 6th
    # newest (just past MAX_RELEASE_CANDIDATES) probes completely. Without
    # the slice, resolve_releases would find and select it; with it, the
    # candidate loop must never even request its archives.
    releases = [f"2026-01-0{n}.0" for n in range(1, 8)]  # 01 (oldest) .. 07 (newest)
    good_release = "2026-01-02.0"  # rank 6 of 7 newest-first: past the cap
    cfg = releases_cfg(themes=("base",))
    requested_releases: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for release in releases:
            if f"/tiles/{release}/" in url:
                requested_releases.add(release)
        return _releases_server(good_release=good_release, themes=cfg.themes)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_releases(
                cfg,
                previous_by_theme={"base": None},
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                listing_xml=_listing_xml_for(*releases),
                style_refs={},
            )

    full_entries, _gateway_entries, warnings = asyncio.run(run())
    assert full_entries["overture-base"] is None
    assert any("no release currently probes completely" in w for w in warnings)
    assert good_release not in requested_releases
    assert requested_releases == {
        "2026-01-07.0",
        "2026-01-06.0",
        "2026-01-05.0",
        "2026-01-04.0",
        "2026-01-03.0",
    }


def test_resolve_releases_stops_at_an_already_expired_deadline_without_crashing():
    # Review I1: a deadline exceeded before any candidate is tried must
    # fall through to the same "no release currently probes completely"
    # branch, with a warning, rather than probing anyway.
    cfg = releases_cfg(themes=("base",))
    client = make_client(_releases_server(good_release="2026-11-18.0", themes=cfg.themes))
    previous_entry = full_entry_fixture(
        build="2026-10-21.0",
        read_url=cfg.url_template.format(release="2026-10-21.0", theme="base"),
    )

    async def run():
        async with client:
            return await resolve_releases(
                cfg,
                previous_by_theme={"base": previous_entry},
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                listing_xml=LISTING_XML,
                style_refs={},
                probe_deadline_seconds=0.0,
            )

    full_entries, _gateway_entries, warnings = asyncio.run(run())
    assert full_entries["overture-base"]["build"] == "2026-10-21.0"  # previous kept, not re-probed
    assert any("deadline" in w and "overture" in w for w in warnings)
    assert any("no release currently probes completely" in w for w in warnings)


def test_resolve_releases_no_complete_release_keeps_previous_build():
    cfg = releases_cfg()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    client = make_client(handler)
    previous_entry = full_entry_fixture(
        build="2026-10-21.0",
        read_url=cfg.url_template.format(release="2026-10-21.0", theme="base"),
        version="bbbb22223333",
        header=header_fixture(maxzoom=15),
        attribution="© OpenStreetMap contributors, Overture Maps Foundation",
        license=None,
    )
    previous_by_theme = {theme: None for theme in cfg.themes}
    previous_by_theme["base"] = previous_entry

    async def run():
        async with client:
            return await resolve_releases(
                cfg,
                previous_by_theme=previous_by_theme,
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                listing_xml=LISTING_XML,
                style_refs={},
            )

    full_entries, gateway_entries, warnings = asyncio.run(run())
    assert full_entries["overture-base"] == previous_entry
    assert full_entries["overture-buildings"] is None
    assert any("no release" in w or "incomplete" in w for w in warnings)


def test_resolve_releases_promotes_old_release_to_previous_build_when_still_reachable():
    cfg = releases_cfg()
    themes = cfg.themes
    new_release = "2026-11-18.0"
    old_release = "2026-10-21.0"
    new_archives = {theme: _archive_for_theme(theme) for theme in themes}
    old_archives = {theme: _archive_for_theme(theme) for theme in themes}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for release, archives in ((new_release, new_archives), (old_release, old_archives)):
            if f"/tiles/{release}/" in url:
                for theme, archive in archives.items():
                    if url.endswith(f"/{theme}.pmtiles"):
                        return make_range_server(archive)(request)
        return httpx.Response(404)

    client = make_client(handler)

    previous_by_theme = {
        theme: full_entry_fixture(
            build=old_release,
            read_url=cfg.url_template.format(release=old_release, theme=theme),
            version="will-be-ignored",
            attribution="© OpenStreetMap contributors, Overture Maps Foundation",
            license=None,
        )
        for theme in themes
    }

    async def run():
        async with client:
            return await resolve_releases(
                cfg,
                previous_by_theme=previous_by_theme,
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                listing_xml=LISTING_XML,
                style_refs={},
            )

    full_entries, gateway_entries, warnings = asyncio.run(run())
    for theme in themes:
        entry = full_entries[f"overture-{theme}"]
        assert entry["build"] == new_release
        assert entry["previous_build"] == old_release
        assert entry["previous_last_ok"] == NOW_ISO
        keys = set(gateway_entries[f"overture-{theme}"])
        assert keys == {f"overture-{theme}/{new_release}", f"overture-{theme}/{old_release}"}


def test_resolve_releases_drops_previous_build_once_unreachable_and_outside_grace():
    cfg = releases_cfg()
    themes = cfg.themes
    new_release = "2026-11-18.0"
    old_release = "2026-09-23.1"  # no longer served at all (simulating deletion)
    new_archives = {theme: _archive_for_theme(theme) for theme in themes}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if f"/tiles/{new_release}/" in url:
            for theme, archive in new_archives.items():
                if url.endswith(f"/{theme}.pmtiles"):
                    return make_range_server(archive)(request)
        return httpx.Response(404)

    client = make_client(handler)
    stale_last_ok = (NOW - timedelta(days=30)).isoformat()
    previous_by_theme = {
        theme: full_entry_fixture(
            build=old_release,
            read_url=cfg.url_template.format(release=old_release, theme=theme),
            version="cccc33334444",
            attribution="© OpenStreetMap contributors, Overture Maps Foundation",
            license=None,
            previous_build="2026-08-01.0",
            previous_read_url=cfg.url_template.format(release="2026-08-01.0", theme=theme),
            previous_version="dddd44445555",
            previous_header=header_fixture(),
            previous_last_probed=stale_last_ok,
            previous_last_ok=stale_last_ok,
        )
        for theme in themes
    }

    async def run():
        async with client:
            return await resolve_releases(
                cfg,
                previous_by_theme=previous_by_theme,
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                listing_xml=LISTING_XML,
                style_refs={},
            )

    full_entries, gateway_entries, warnings = asyncio.run(run())
    for theme in themes:
        entry = full_entries[f"overture-{theme}"]
        assert entry["build"] == new_release
        # old_release 404s now and the one before it is outside the 7-day
        # grace window: nothing survives as previous_build.
        assert entry["previous_build"] is None
        assert set(gateway_entries[f"overture-{theme}"]) == {f"overture-{theme}/{new_release}"}
        assert any("dropped" in w for w in warnings)


# --- resolve_releases: previous build re-verified every run (steady state) ----


def test_resolve_releases_reverifies_previous_build_even_when_current_is_unchanged():
    """The review's core finding: once the current build stops changing, the
    previous build must still be re-probed every run, not carried forward
    verbatim. Runs the SAME transport/config across three consecutive
    "days": day 1 demotes an old release to previous_build; day 2 (current
    still unchanged) re-probes it and keeps it, refreshing previous_last_ok;
    day 3 the old release's archive disappears entirely but the grace
    window (based on day 2's refreshed previous_last_ok) is not yet up, so
    it is still kept; a run just past the grace window drops it.
    """
    cfg = releases_cfg(themes=("base",))
    new_release = "2026-11-18.0"
    old_release = "2026-10-21.0"
    new_archive = _archive_for_theme("base")
    old_archive = _archive_for_theme("base")
    old_release_available = {"value": True}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if f"/tiles/{new_release}/" in url:
            return make_range_server(new_archive)(request)
        if f"/tiles/{old_release}/" in url and old_release_available["value"]:
            return make_range_server(old_archive)(request)
        return httpx.Response(404)

    async def run_once(previous_by_theme, now_iso):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await resolve_releases(
                cfg,
                previous_by_theme=previous_by_theme,
                client=c,
                limiter=Limiter(),
                now_iso=now_iso,
                listing_xml=LISTING_XML,
                style_refs={},
            )

    day1 = NOW
    # Seed day 1 as if "new_release" was already current before day 1 and
    # old_release had already become the previous build on an earlier
    # transition.
    previous_after_day1 = full_entry_fixture(
        build=new_release,
        read_url=cfg.url_template.format(release=new_release, theme="base"),
        attribution="© OpenStreetMap contributors, Overture Maps Foundation",
        license=None,
        previous_build=old_release,
        previous_read_url=cfg.url_template.format(release=old_release, theme="base"),
        previous_version="whatever",
        previous_header=header_fixture(),
        previous_last_probed=day1.isoformat(),
        previous_last_ok=day1.isoformat(),
    )

    day2 = day1 + timedelta(days=1)
    full_entries2, gw2, warnings2 = asyncio.run(
        run_once({"base": previous_after_day1}, day2.isoformat())
    )
    entry2 = full_entries2["overture-base"]
    assert entry2["build"] == new_release
    assert entry2["previous_build"] == old_release
    # Re-probed and refreshed, not carried forward verbatim.
    assert entry2["previous_last_ok"] == day2.isoformat()
    assert entry2["previous_last_probed"] == day2.isoformat()
    assert warnings2 == []

    # Day 3: the old release's archive disappears, but day 2's refreshed
    # previous_last_ok means the 7-day grace window has not elapsed yet.
    old_release_available["value"] = False
    day3 = day2 + timedelta(days=6)  # 6 days after day2's last_ok: still within 7
    full_entries3, gw3, warnings3 = asyncio.run(run_once({"base": entry2}, day3.isoformat()))
    entry3 = full_entries3["overture-base"]
    assert entry3["previous_build"] == old_release
    assert entry3["previous_last_ok"] == day2.isoformat()  # not refreshed: probe failed
    assert any("grace window" in w for w in warnings3)
    assert set(gw3["overture-base"]) == {
        f"overture-base/{new_release}",
        f"overture-base/{old_release}",
    }

    # A run exactly 7 days after the last successful probe (day2) is no
    # longer within the grace window: dropped.
    day4 = day2 + timedelta(days=7)
    full_entries4, gw4, warnings4 = asyncio.run(run_once({"base": entry3}, day4.isoformat()))
    entry4 = full_entries4["overture-base"]
    assert entry4["previous_build"] is None
    assert any("dropped" in w for w in warnings4)
    assert set(gw4["overture-base"]) == {f"overture-base/{new_release}"}


# --- resolve_basemaps: full end-to-end wiring, validated against the schemas --


def test_resolve_basemaps_end_to_end_validates_against_manifest_schemas(tmp_path):
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    protomaps_url = f"{PUBLIC_BASE}/basemaps/protomaps.json"
    (styles_dir / "protomaps-light.json").write_text(
        json.dumps({"sources": {"protomaps": {"type": "vector", "url": protomaps_url}}})
    )

    protomaps_layer = {"id": "protomaps", "fields": {}, "minzoom": 0, "maxzoom": 10}
    protomaps_archive = build_archive(
        tile_type=TileType.MVT, metadata={"vector_layers": [protomaps_layer]}
    )
    overture_cfg = releases_cfg()
    good_release = "2026-11-18.0"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == PROTOMAPS_URL:
            return make_range_server(protomaps_archive)(request)
        if "overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/?" in url:
            return httpx.Response(200, content=LISTING_XML)
        if f"/tiles/{good_release}/" in url:
            for theme in overture_cfg.themes:
                if url.endswith(f"/{theme}.pmtiles"):
                    return make_range_server(_archive_for_theme(theme))(request)
        return httpx.Response(404)

    client = make_client(handler)
    config = BasemapsConfig(single=(single_cfg(),), releases=(overture_cfg,))

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=None,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())

    full_schema = json.loads((REPO_ROOT / "schema" / "manifest-full.schema.json").read_text())
    gateway_schema = json.loads((REPO_ROOT / "schema" / "manifest-gateway.schema.json").read_text())
    full_doc = {
        "schema": 1,
        "generated": NOW_ISO,
        "registry_generated": None,
        "catalogs": {},
        "tilesets": {},
        "rasters": {},
        "styles": {},
        "basemaps": result.full_basemaps,
        "warnings": [],
    }
    gateway_doc = {
        "schema": 1,
        "generated": NOW_ISO,
        "vector": {},
        "basemaps": result.gateway_basemaps,
    }
    jsonschema.validate(full_doc, full_schema)
    jsonschema.validate(gateway_doc, gateway_schema)

    assert "protomaps" in result.full_basemaps
    assert result.full_basemaps["protomaps"]["styles"] == ["protomaps-light"]
    assert "overture-base" in result.full_basemaps
    assert result.tilejson["protomaps"]["tiles"] == [
        f"{PUBLIC_BASE}/basemaps/tiles/protomaps/{result.full_basemaps['protomaps']['build']}/{{z}}/{{x}}/{{y}}.mvt"
    ]
    assert result.tilejson["protomaps"]["tilejson"] == "3.0.0"
    assert result.tilejson["protomaps"]["scheme"] == "xyz"
    assert result.tilejson["protomaps"]["vector_layers"] == [
        {"id": "protomaps", "fields": {}, "minzoom": 0, "maxzoom": 10}
    ]
    overture_build = result.full_basemaps["overture-base"]["build"]
    assert result.tilejson["overture-base"]["vector_layers"] == [
        {"id": "base", "fields": {}, "minzoom": 0, "maxzoom": 10}
    ]
    assert result.tilejson["overture-base"]["tiles"] == [
        f"{PUBLIC_BASE}/basemaps/tiles/overture-base/{overture_build}/{{z}}/{{x}}/{{y}}.mvt"
    ]


# --- gateway_entries_for / tilejson_from_entry: used by the CLI's carry-forward


def test_gateway_entries_for_includes_current_and_previous_build():
    entry = full_entry_fixture(
        previous_build="old-build",
        previous_read_url="https://example.com/old.pmtiles",
        previous_version="old-build",
        previous_header=header_fixture(maxzoom=8),
    )
    entries = gateway_entries_for("protomaps", entry)
    assert set(entries) == {"protomaps/aaaa11112222", "protomaps/old-build"}
    assert entries["protomaps/old-build"]["u"] == "https://example.com/old.pmtiles"
    assert entries["protomaps/old-build"]["z"] == [0, 8]


def test_tilejson_from_entry_needs_no_config():
    layer = {"id": "x", "fields": {}, "minzoom": 0, "maxzoom": 1}
    entry = full_entry_fixture(vector_layers=[layer])
    tilejson = tilejson_from_entry("protomaps", entry)
    assert tilejson["tiles"] == [
        f"{PUBLIC_BASE}/basemaps/tiles/protomaps/aaaa11112222/{{z}}/{{x}}/{{y}}.mvt"
    ]
    assert tilejson["vector_layers"] == entry["vector_layers"]
    assert tilejson["portolan:source"] == entry["read_url"]


# --- robustness against a malformed previous manifest (review round 2) -------
#
# No manifest of the pre-flattening ("previous_build" as a nested dict)
# shape has ever actually been published, so there is no migration here --
# the property that matters for a nightly job is that ANY malformed
# previous basemap entry (wrong shape, wrong type, missing fields) is
# tolerated: treated as "no previous state", with a warning naming the
# set and never the raw malformed content, rather than crashing the build.


def _single_theme_handler(*, release: str, archive: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        if f"/tiles/{release}/" in str(request.url):
            return make_range_server(archive)(request)
        return httpx.Response(404)

    return handler


# The three scenarios that used to live here (a nested-dict previous_build,
# a missing previous_* sibling, a non-object previous_header) fed directly
# into resolve_releases's hand-built previous_by_theme. Under round 3's
# design that is no longer a real scenario: resolve_releases/resolve_single
# only ever receive an already-normalized `previous` (normalize_previous_entry
# is the single boundary, called once by resolve_basemaps before either is
# reached), so these are now covered as normalize_previous_entry unit tests
# and resolve_basemaps integration tests, below.


@pytest.mark.parametrize("malformed_basemaps", [[], "oops", None])
def test_resolve_basemaps_tolerates_a_malformed_basemaps_section(tmp_path, malformed_basemaps):
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    archive = build_archive(tile_type=TileType.MVT)
    client = make_client(make_range_server(archive))
    config = BasemapsConfig(single=(single_cfg(),), releases=())
    previous_full = {"basemaps": malformed_basemaps}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    assert "protomaps" in result.full_basemaps
    assert any("malformed" in w for w in result.warnings)


def test_resolve_basemaps_current_entry_missing_build_is_treated_as_no_previous(tmp_path):
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    archive = build_archive(tile_type=TileType.MVT)
    client = make_client(make_range_server(archive))
    config = BasemapsConfig(single=(single_cfg(),), releases=())
    # Missing "build"/"read_url": not usable as a previous record at all.
    previous_full = {"basemaps": {"protomaps": {"license": "ODbL"}}}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    assert "protomaps" in result.full_basemaps
    assert result.full_basemaps["protomaps"]["previous_build"] is None
    assert any("malformed" in w and "protomaps" in w for w in result.warnings)


def test_resolve_basemaps_isolates_one_sets_internal_error_from_another(tmp_path, monkeypatch):
    """An unexpected exception resolving one set must not take down the
    other set's resolution or the rest of the build."""
    import portolan_tiles_sync.basemaps as basemaps_mod

    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(basemaps_mod, "resolve_single", boom)

    overture_cfg = releases_cfg(themes=("base",))
    release = "2026-11-18.0"
    archive = _archive_for_theme("base")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/?" in url:
            return httpx.Response(200, content=LISTING_XML)
        if f"/tiles/{release}/" in url:
            return make_range_server(archive)(request)
        return httpx.Response(404)

    client = make_client(handler)
    config = BasemapsConfig(single=(single_cfg(),), releases=(overture_cfg,))

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=None,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    assert "protomaps" not in result.full_basemaps
    assert any(
        "protomaps" in w and "internal error" in w and "RuntimeError" in w
        for w in result.warnings
    )
    # The other set resolved normally in the same run.
    assert "overture-base" in result.full_basemaps
    assert result.full_basemaps["overture-base"]["build"] == release


def test_resolve_basemaps_isolated_error_carries_forward_a_well_formed_previous_entry(
    tmp_path, monkeypatch
):
    import portolan_tiles_sync.basemaps as basemaps_mod

    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(basemaps_mod, "resolve_single", boom)

    client = make_client(lambda request: httpx.Response(404))
    config = BasemapsConfig(single=(single_cfg(),), releases=())
    previous_entry = full_entry_fixture()
    previous_full = {"basemaps": {"protomaps": previous_entry}}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    assert result.full_basemaps["protomaps"] == previous_entry
    assert f"protomaps/{previous_entry['build']}" in result.gateway_basemaps
    assert any("internal error" in w for w in result.warnings)


def test_resolve_basemaps_isolates_a_naive_previous_last_ok_as_an_internal_error(tmp_path):
    # Review I4: normalize_previous_entry's _is_valid_iso_or_none accepts a
    # timezone-naive previous_last_ok (it only checks that
    # datetime.fromisoformat parses, not awareness), so _within_grace can
    # still raise TypeError subtracting it from the aware now_iso. This is
    # the "basemaps._within_grace" call site the review names as already
    # guarded: resolve_basemaps's per-set isolation must turn that
    # exception into a warning and carry the previous entry forward
    # unchanged, never crash the run.
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    cfg = releases_cfg(themes=("base",))
    old_release = "2026-10-21.0"
    previous_entry = full_entry_fixture(
        previous_build=old_release,
        previous_read_url=cfg.url_template.format(release=old_release, theme="base"),
        previous_version="bbbb22223333",
        previous_header=header_fixture(),
        previous_last_ok="2026-11-20T00:00:00",  # naive: no UTC offset
    )
    previous_full = {"basemaps": {"overture-base": previous_entry}}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/?" in url:
            return httpx.Response(200, content=LISTING_XML)
        return httpx.Response(404)  # every archive URL, including old_release's, 404s

    client = make_client(handler)
    config = BasemapsConfig(single=(), releases=(cfg,))

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    assert any(
        "overture" in w and "internal error" in w and "TypeError" in w for w in result.warnings
    )
    assert result.full_basemaps["overture-base"]["previous_last_ok"] == "2026-11-20T00:00:00"


# --- normalize_previous_entry: the one normalizing reader (review round 3) --
#
# Replaces the scattered is_valid_basemap_entry/_unflatten_previous* checks:
# one function, called at the single boundary where a previous manifest is
# read, returns a brand-new dict (never the input object, never an unknown
# key) or None, plus warnings that name the set and field but never echo
# raw values.

GOOD_HEADER = {
    "tile_type": "mvt",
    "tile_compression": "gzip",
    "minzoom": 0,
    "maxzoom": 10,
    "bounds": [-180.0, -85.0, 180.0, 85.0],
    "center": [0.0, 0.0, 2],
}

MALFORMED_STATE_WARNING = (
    "basemap set 'protomaps': previous entry is malformed; "
    "treated as having no previous state"
)
MALFORMED_PREVIOUS_BUILD_WARNING = (
    "basemap set 'protomaps': previous build record malformed; dropped"
)


def good_raw_entry(**overrides) -> dict:
    entry = {
        "build": "abcdef012345",
        "read_url": "https://example.com/v4.pmtiles",
        "version": "abcdef012345",
        "header": dict(GOOD_HEADER),
        "attribution": "© OpenStreetMap contributors, Protomaps",
        "license": "ODbL",
        "styles": ["protomaps-light"],
        "vector_layers": [{"id": "roads", "fields": {}, "minzoom": 0, "maxzoom": 5}],
        "previous_build": None,
        "previous_read_url": None,
        "previous_version": None,
        "previous_header": None,
        "previous_last_probed": None,
        "previous_last_ok": None,
    }
    entry.update(overrides)
    return entry


def good_previous_fields(**overrides) -> dict:
    fields = {
        "previous_build": "111111111111",
        "previous_read_url": "https://example.com/old.pmtiles",
        "previous_version": "111111111111",
        "previous_header": dict(GOOD_HEADER),
        "previous_last_probed": NOW_ISO,
        "previous_last_ok": NOW_ISO,
    }
    fields.update(overrides)
    return fields


BAD_BUILDS = ["../../evil", "a/b", "..", "", "x" * 65, 12345]
BAD_READ_URLS = [
    "http://example.com/v4.pmtiles",
    "ftp://example.com/v4.pmtiles",
    "https://user@example.com/v4.pmtiles",
    "https://example.com:8443/v4.pmtiles",
    404,
]
BAD_VERSIONS = ["not-hex-at-all", "ABCDEF012345", "abcdef01234", 12345]


def test_normalize_previous_entry_none_raw_is_no_previous_state_without_a_warning():
    entry, warnings = normalize_previous_entry("protomaps", None)
    assert entry is None
    assert warnings == []


@pytest.mark.parametrize("bad", [[], "oops", 42, True])
def test_normalize_previous_entry_rejects_a_non_object_raw(bad):
    entry, warnings = normalize_previous_entry("protomaps", bad)
    assert entry is None
    assert warnings == [MALFORMED_STATE_WARNING]


@pytest.mark.parametrize("bad_build", BAD_BUILDS)
def test_normalize_previous_entry_rejects_bad_current_build(bad_build):
    entry, warnings = normalize_previous_entry("protomaps", good_raw_entry(build=bad_build))
    assert entry is None
    assert warnings == [MALFORMED_STATE_WARNING]


@pytest.mark.parametrize("bad_build", BAD_BUILDS)
def test_normalize_previous_entry_rejects_bad_previous_build(bad_build):
    raw = good_raw_entry(**good_previous_fields(previous_build=bad_build))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    assert entry["build"] == raw["build"]  # current part kept
    assert entry["previous_build"] is None
    assert entry["previous_read_url"] is None
    assert warnings == [MALFORMED_PREVIOUS_BUILD_WARNING]
    if bad_build:  # "" is trivially "not in" every string; skip it there
        assert str(bad_build) not in str(warnings)


@pytest.mark.parametrize("bad_read_url", BAD_READ_URLS)
def test_normalize_previous_entry_rejects_bad_current_read_url(bad_read_url):
    entry, warnings = normalize_previous_entry(
        "protomaps", good_raw_entry(read_url=bad_read_url)
    )
    assert entry is None
    assert warnings == [MALFORMED_STATE_WARNING]


@pytest.mark.parametrize("bad_read_url", BAD_READ_URLS)
def test_normalize_previous_entry_rejects_bad_previous_read_url(bad_read_url):
    raw = good_raw_entry(**good_previous_fields(previous_read_url=bad_read_url))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry["previous_build"] is None
    assert warnings == [MALFORMED_PREVIOUS_BUILD_WARNING]


@pytest.mark.parametrize("bad_version", BAD_VERSIONS)
def test_normalize_previous_entry_rejects_bad_current_version(bad_version):
    entry, warnings = normalize_previous_entry("protomaps", good_raw_entry(version=bad_version))
    assert entry is None
    assert warnings == [MALFORMED_STATE_WARNING]


@pytest.mark.parametrize("bad_version", BAD_VERSIONS)
def test_normalize_previous_entry_rejects_bad_previous_version(bad_version):
    raw = good_raw_entry(**good_previous_fields(previous_version=bad_version))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry["previous_build"] is None
    assert warnings == [MALFORMED_PREVIOUS_BUILD_WARNING]


def test_normalize_previous_entry_rejects_an_unknown_tile_type():
    raw = good_raw_entry(header={**GOOD_HEADER, "tile_type": "exe"})
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is None
    assert warnings == [MALFORMED_STATE_WARNING]


def test_normalize_previous_entry_rejects_minzoom_above_30():
    raw = good_raw_entry(header={**GOOD_HEADER, "minzoom": 31, "maxzoom": 31})
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is None


def test_normalize_previous_entry_rejects_minzoom_greater_than_maxzoom():
    raw = good_raw_entry(header={**GOOD_HEADER, "minzoom": 10, "maxzoom": 5})
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is None


def test_normalize_previous_entry_rejects_non_integer_zooms():
    raw = good_raw_entry(header={**GOOD_HEADER, "minzoom": 0.5})
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is None


def test_normalize_previous_entry_rejects_a_malformed_previous_header():
    raw = good_raw_entry(**good_previous_fields(previous_header="not-an-object"))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry["previous_build"] is None
    assert warnings == [MALFORMED_PREVIOUS_BUILD_WARNING]


def test_normalize_previous_entry_rejects_a_bad_previous_last_ok():
    raw = good_raw_entry(**good_previous_fields(previous_last_ok="not-a-timestamp"))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry["previous_build"] is None
    assert warnings == [MALFORMED_PREVIOUS_BUILD_WARNING]


def test_normalize_previous_entry_accepts_previous_last_ok_none():
    raw = good_raw_entry(**good_previous_fields(previous_last_ok=None))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert warnings == []
    assert entry["previous_build"] == "111111111111"
    assert entry["previous_last_ok"] is None


def test_normalize_previous_entry_drops_an_unknown_extra_key():
    raw = good_raw_entry()
    raw["mystery_field"] = "should not survive"
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    assert "mystery_field" not in entry
    assert "mystery_field" not in json.dumps(entry)


def test_normalize_previous_entry_defaults_malformed_simple_fields_safely():
    raw = good_raw_entry(attribution=123, license=[1, 2], styles="not-a-list", vector_layers=None)
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    # sanitize.plain_attribution answers "" for a non-string, and the
    # registry path stores exactly that (review fix round 5, ruling B).
    assert entry["attribution"] == ""
    assert entry["license"] is None
    assert entry["styles"] == []
    assert entry["vector_layers"] == []


def test_normalize_previous_entry_round_trips_a_fully_valid_entry_unchanged():
    raw = good_raw_entry(**good_previous_fields())
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert warnings == []
    assert entry == raw
    # Steady-state runs must not churn full.json (it is written with
    # json.dumps(..., sort_keys=True)): prove byte-identity that way too.
    assert json.dumps(entry, sort_keys=True) == json.dumps(raw, sort_keys=True)


# --- the reviewer's nested-dict previous_build, through all four reachable
# paths (review round 3: this must never crash, and the raw value must
# never survive into full.json, gateway.json or the emitted TileJSON) -----


def _nested_previous_build() -> dict:
    return {
        "build": "old-release",
        "read_url": "https://example.com/old.pmtiles",
        "version": "old-version",
        "header": header_fixture(),
    }


def test_nested_previous_build_through_normal_resolution_with_unchanged_build(tmp_path):
    """(1) normal resolution with an unchanged build. Uses a `releases`
    config (not `single`): only there can a previous_build meaningfully
    survive a successful, build-unchanged resolution at all -- `single`'s
    own success path always discards it unconditionally (there is only
    ever one URL, so a previous build can never be re-verified as itself;
    see resolve_single), so it would not actually exercise this path."""
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    cfg = releases_cfg(themes=("base",))
    release = "2026-11-18.0"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/?" in url:
            return httpx.Response(200, content=LISTING_XML)
        if f"/tiles/{release}/" in url:
            return make_range_server(_archive_for_theme("base"))(request)
        return httpx.Response(404)

    client = make_client(handler)
    previous_entry = full_entry_fixture(build=release)
    previous_entry["previous_build"] = _nested_previous_build()
    config = BasemapsConfig(single=(), releases=(cfg,))
    previous_full = {"basemaps": {"overture-base": previous_entry}}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    entry = result.full_basemaps["overture-base"]
    assert entry["build"] == release
    assert entry["previous_build"] is None
    assert set(result.gateway_basemaps) == {f"overture-base/{release}"}
    assert any("malformed" in w and "overture-base" in w for w in result.warnings)
    tilejson = result.tilejson["overture-base"]
    assert tilejson["tiles"] == [
        f"{PUBLIC_BASE}/basemaps/tiles/overture-base/{release}/{{z}}/{{x}}/{{y}}.mvt"
    ]
    assert "old-release" not in json.dumps(result.full_basemaps)
    assert "old-release" not in json.dumps(result.gateway_basemaps)
    assert "old-release" not in json.dumps(tilejson)


def test_nested_previous_build_through_resolve_single_probe_failure(tmp_path):
    """(2) resolve_single's probe-failure branch."""
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    client = make_client(lambda request: httpx.Response(404))
    config = BasemapsConfig(single=(single_cfg(),), releases=())
    previous_entry = full_entry_fixture()
    previous_entry["previous_build"] = _nested_previous_build()
    previous_full = {"basemaps": {"protomaps": previous_entry}}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    entry = result.full_basemaps["protomaps"]
    assert entry["build"] == previous_entry["build"]
    assert entry["previous_build"] is None
    assert "old-release" not in json.dumps(result.full_basemaps)
    assert "old-release" not in json.dumps(result.gateway_basemaps)
    assert any("malformed" in w for w in result.warnings)


def test_nested_previous_build_through_internal_error_guard(tmp_path, monkeypatch):
    """(3) the internal-error guard's carry-forward."""
    import portolan_tiles_sync.basemaps as basemaps_mod

    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(basemaps_mod, "resolve_single", boom)
    client = make_client(lambda request: httpx.Response(404))
    config = BasemapsConfig(single=(single_cfg(),), releases=())
    previous_entry = full_entry_fixture()
    previous_entry["previous_build"] = _nested_previous_build()
    previous_full = {"basemaps": {"protomaps": previous_entry}}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    entry = result.full_basemaps["protomaps"]
    assert entry["previous_build"] is None
    assert "old-release" not in json.dumps(result.full_basemaps)
    assert "old-release" not in json.dumps(result.gateway_basemaps)
    assert any("internal error" in w for w in result.warnings)
    assert any("malformed" in w for w in result.warnings)


# --- normalize_previous_entry: value-level rules for every field it keeps ---
#
# Review round 4: the function must rebuild every value from validated
# primitives or drop it -- no aliasing of the caller's nested containers, and
# no field validated by Python type alone.

MARKER = "ZZHOSTILEZZ"


def _containers(node, found=None):
    """Every dict/list object reachable in ``node``, by identity."""
    if found is None:
        found = []
    if isinstance(node, dict):
        found.append(node)
        for value in node.values():
            _containers(value, found)
    elif isinstance(node, list):
        found.append(node)
        for value in node:
            _containers(value, found)
    return found


def test_normalize_previous_entry_shares_no_container_with_its_input():
    raw = good_raw_entry(**good_previous_fields())
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert warnings == []
    before = json.dumps(entry, sort_keys=True)

    raw_container_ids = {id(container) for container in _containers(raw)}
    for container in _containers(entry):
        assert id(container) not in raw_container_ids, "result aliases an input container"

    # Deep-mutate every nested container of the input afterwards.
    raw["header"]["tile_type"] = "png"
    raw["header"]["bounds"].append(999)
    raw["header"]["center"][0] = 999
    raw["previous_header"]["minzoom"] = 7
    raw["previous_header"]["bounds"].clear()
    raw["vector_layers"][0]["id"] = "mutated"
    raw["vector_layers"][0]["fields"]["sneaky"] = MARKER
    raw["vector_layers"].append({"id": "appended"})
    raw["styles"].append("appended-style")

    assert json.dumps(entry, sort_keys=True) == before


# --- header.tile_compression: a closed vocabulary, not just "a string" -----

BAD_COMPRESSIONS = ["<script>evil()</script>", "GZIP", "deflate", "", 2, None]


@pytest.mark.parametrize("bad", BAD_COMPRESSIONS)
def test_normalize_previous_entry_rejects_an_unknown_current_tile_compression(bad):
    raw = good_raw_entry(header={**GOOD_HEADER, "tile_compression": bad})
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is None
    assert warnings == [MALFORMED_STATE_WARNING]


@pytest.mark.parametrize("bad", BAD_COMPRESSIONS)
def test_normalize_previous_entry_rejects_an_unknown_previous_tile_compression(bad):
    raw = good_raw_entry(
        **good_previous_fields(previous_header={**GOOD_HEADER, "tile_compression": bad})
    )
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    assert entry["previous_build"] is None
    assert warnings == [MALFORMED_PREVIOUS_BUILD_WARNING]


def test_normalize_previous_entry_accepts_every_name_in_the_pmtiles_vocabulary():
    from portolan_tiles_sync.pmtiles import COMPRESSIONS

    for name in COMPRESSIONS.values():
        raw = good_raw_entry(header={**GOOD_HEADER, "tile_compression": name})
        entry, warnings = normalize_previous_entry("protomaps", raw)
        assert entry is not None, name
        assert entry["header"]["tile_compression"] == name


# --- header.bounds / header.center -----------------------------------------


@pytest.mark.parametrize(
    "bounds",
    [
        [-180.0, -85.0, 180.0],  # only 3 items
        "ZZHOSTILEZZ-not-a-list",
        [-180.0, -85.0, 180.0, float("nan")],
        [-180.0, -85.0, 180.0, float("inf")],
        [-180.0, -85.0, 180.0, True],
        [-180.0, -85.0, 180.0, 85.0, 1.0],  # 5 items
    ],
)
def test_normalize_previous_entry_omits_a_malformed_bounds(bounds):
    raw = good_raw_entry(header={**GOOD_HEADER, "bounds": bounds})
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    assert "bounds" not in entry["header"]
    assert MARKER not in json.dumps(entry)


@pytest.mark.parametrize(
    "center",
    [[0.0, 0.0], "ZZHOSTILEZZ", [0.0, 0.0, float("nan")], [0.0, 0.0, True], [0, 0, 2, 2]],
)
def test_normalize_previous_entry_omits_a_malformed_center(center):
    raw = good_raw_entry(header={**GOOD_HEADER, "center": center})
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    assert "center" not in entry["header"]
    assert MARKER not in json.dumps(entry)


def test_tilejson_omits_bounds_and_center_the_header_does_not_have():
    raw = good_raw_entry(header={**GOOD_HEADER, "bounds": "nope", "center": "nope"})
    entry, _ = normalize_previous_entry("protomaps", raw)
    document = tilejson_from_entry("protomaps", entry)
    assert "bounds" not in document
    assert "center" not in document
    assert document["minzoom"] == GOOD_HEADER["minzoom"]


# --- vector_layers ----------------------------------------------------------


def _layers(raw_layers):
    raw = good_raw_entry(vector_layers=raw_layers)
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    return entry["vector_layers"], warnings


@pytest.mark.parametrize("item", ["a string", 42, None, [], True])
def test_normalize_previous_entry_drops_a_non_object_vector_layer(item):
    layers, warnings = _layers([item])
    assert layers == []
    assert len(warnings) == 1
    assert "vector_layers" in warnings[0] and "protomaps" in warnings[0]


@pytest.mark.parametrize("bad_id", [None, "", 42, True])
def test_normalize_previous_entry_drops_a_vector_layer_with_an_unusable_id(bad_id):
    layers, warnings = _layers([{"id": bad_id, "fields": {}}])
    assert layers == []
    assert len(warnings) == 1


@pytest.mark.parametrize(
    ("raw_id", "expected"),
    [
        ("x" * 501, "x" * 500),
        ("with\x00null", "withnull"),
        ("tab\tseparated", "tabseparated"),
        ("nl\nhere", "nlhere"),
    ],
)
def test_normalize_previous_entry_cleans_a_layer_id_the_shared_way(raw_id, expected):
    # review fix round 5, ruling B: vector_layers goes through
    # sanitize.bounded_vector_layers, the very function probe.py applies to
    # freshly probed metadata -- so a layer id is control-stripped and cut
    # to 500 characters here exactly as it is for a registry tileset,
    # rather than costing the whole layer.
    layers, _warnings = _layers([{"id": raw_id, "fields": {}}])
    assert layers == [{"id": expected, "fields": {}}]


def test_normalize_previous_entry_keeps_a_500_character_layer_id():
    layers, warnings = _layers([{"id": "x" * 500}])
    assert layers == [{"id": "x" * 500}]
    assert warnings == []


def test_normalize_previous_entry_cuts_a_long_layer_description():
    layers, _warnings = _layers([{"id": "roads", "description": "d" * 1500 + MARKER}])
    # sanitize.display_text marks the cut with an ellipsis, within the cap.
    assert layers[0]["description"] == "d" * 1000 + "\u2026"
    assert MARKER not in json.dumps(layers)


@pytest.mark.parametrize("bad_description", [{"nested": MARKER}, [MARKER], 42, True])
def test_normalize_previous_entry_drops_a_non_string_layer_description(bad_description):
    layers, _warnings = _layers([{"id": "roads", "description": bad_description}])
    assert layers == [{"id": "roads"}]
    assert MARKER not in json.dumps(layers)


@pytest.mark.parametrize("bad_zoom", [True, False, 0.5, "3", 31, -1, {"z": MARKER}])
def test_normalize_previous_entry_drops_a_bad_layer_zoom(bad_zoom):
    layers, _warnings = _layers([{"id": "roads", "minzoom": bad_zoom, "maxzoom": 5}])
    assert layers == [{"id": "roads", "maxzoom": 5}]
    assert MARKER not in json.dumps(layers)


def test_normalize_previous_entry_drops_unexpected_layer_keys():
    layers, warnings = _layers(
        [{"id": "roads", "source": {"url": f"https://evil.example/{MARKER}"}, "paint": MARKER}]
    )
    assert layers == [{"id": "roads"}]
    assert MARKER not in json.dumps(layers)


@pytest.mark.parametrize("bad_fields", ["nope", 42, [MARKER], True])
def test_normalize_previous_entry_drops_non_object_layer_fields(bad_fields):
    layers, _warnings = _layers([{"id": "roads", "fields": bad_fields}])
    # The key survives as an empty map (the layer offered "fields"); nothing
    # of the hostile value does.
    assert layers == [{"id": "roads", "fields": {}}]
    assert MARKER not in json.dumps(layers)


def test_normalize_previous_entry_drops_non_string_field_keys_and_values():
    layers, warnings = _layers(
        [{"id": "roads", "fields": {"name": "String", "n": 42, "bad": {"x": MARKER}}}]
    )
    assert layers == [{"id": "roads", "fields": {"name": "String"}}]
    assert len(warnings) == 1
    assert MARKER not in json.dumps(layers)


def test_normalize_previous_entry_drops_an_over_long_field_key_and_cuts_the_value():
    layers, warnings = _layers(
        [
            {
                "id": "roads",
                "fields": {
                    "k" * 201 + MARKER: "String",
                    "name": "v" * 250 + MARKER,
                    "ctrl\x00key": "ok\x00value",
                },
            }
        ]
    )
    fields = layers[0]["fields"]
    assert "name" in fields
    assert fields["name"] == "v" * 200
    assert fields["ctrlkey"] == "okvalue"
    # The over-long key is cut to 200 characters by the shared rule rather
    # than dropped, so the marker that sat past the cut is gone either way.
    assert "k" * 200 in fields
    assert len(fields) == 3
    assert MARKER not in json.dumps(layers)


def test_normalize_previous_entry_caps_layer_fields_at_500():
    raw_fields = {f"f{index}": "String" for index in range(501)}
    layers, _warnings = _layers([{"id": "roads", "fields": raw_fields}])
    assert len(layers[0]["fields"]) == 500


def test_normalize_previous_entry_caps_vector_layers_at_1000():
    raw_layers = [{"id": f"layer{index}"} for index in range(1001)]
    layers, warnings = _layers(raw_layers)
    assert len(layers) == 1000
    assert len(warnings) == 1


def test_normalize_previous_entry_warns_once_for_many_dropped_layers():
    layers, warnings = _layers(["nope", {"id": ""}, {"id": "ok", "evil": MARKER}])
    assert layers == [{"id": "ok"}]
    assert len(warnings) == 1


def test_normalize_previous_entry_keeps_well_formed_vector_layers_silently():
    good = [
        {"id": "roads", "description": "Roads", "minzoom": 0, "maxzoom": 15, "fields": {"n": "S"}},
        {"id": "water"},
    ]
    layers, warnings = _layers(good)
    assert layers == good
    assert warnings == []


# --- styles -----------------------------------------------------------------


def test_normalize_previous_entry_drops_unsafe_styles_entries():
    raw = good_raw_entry(
        styles=["protomaps-light", f"../../{MARKER}", 42, None, "a" * 65, f"<img>{MARKER}"]
    )
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry["styles"] == ["protomaps-light"]
    assert len(warnings) == 1
    assert "styles" in warnings[0] and "protomaps" in warnings[0]
    assert MARKER not in json.dumps(entry)


def test_normalize_previous_entry_caps_styles_at_100():
    raw = good_raw_entry(styles=[f"style-{index}" for index in range(101)])
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert len(entry["styles"]) == 100
    assert len(warnings) == 1


# --- attribution / license --------------------------------------------------


def test_normalize_previous_entry_makes_attribution_plain_text():
    raw = good_raw_entry(attribution=f'<img src=x onerror={MARKER}> A  &  B <b>"c"</b>')
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert MARKER not in entry["attribution"]
    assert "<" not in entry["attribution"] and ">" not in entry["attribution"]
    assert entry["attribution"] == "A &amp; B &quot;c&quot;"


def test_normalize_previous_entry_keeps_a_bare_url_attribution_as_text():
    raw = good_raw_entry(attribution="see https://evil.example/x")
    entry, _ = normalize_previous_entry("protomaps", raw)
    # A bare URL is plain text, not markup: the rule only strips tags and
    # escapes the four characters, so it survives as text (it never becomes
    # a style/TileJSON source URL -- those are rebuilt from PUBLIC_BASE).
    assert entry["attribution"] == "see https://evil.example/x"


def test_normalize_previous_entry_cuts_attribution_to_500_characters():
    raw = good_raw_entry(attribution="a" * 600 + MARKER)
    entry, _ = normalize_previous_entry("protomaps", raw)
    assert entry["attribution"] == "a" * 500
    assert MARKER not in json.dumps(entry)


def test_normalize_previous_entry_collapses_attribution_whitespace():
    raw = good_raw_entry(attribution="  A \n\t B  ")
    entry, _ = normalize_previous_entry("protomaps", raw)
    assert entry["attribution"] == "A B"


@pytest.mark.parametrize("bad_license", ["L" * 101 + MARKER, f"ODbL\x00{MARKER}", 42, True, []])
def test_normalize_previous_entry_drops_an_unsafe_license(bad_license):
    entry, _ = normalize_previous_entry("protomaps", good_raw_entry(license=bad_license))
    assert entry["license"] is None
    assert MARKER not in json.dumps(entry)


def test_normalize_previous_entry_keeps_a_100_character_license():
    entry, _ = normalize_previous_entry("protomaps", good_raw_entry(license="L" * 100))
    assert entry["license"] == "L" * 100


# --- timestamps -------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_timestamp", [MARKER, "2026-13-45T99:99:99", "2026-11-25T00:00:00+00:00" + "0" * 40, 42]
)
def test_normalize_previous_entry_drops_a_malformed_previous_last_probed(bad_timestamp):
    raw = good_raw_entry(**good_previous_fields(previous_last_probed=bad_timestamp))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry["previous_last_probed"] is None
    assert entry["previous_build"] == "111111111111"  # not gating
    assert MARKER not in json.dumps(entry)


@pytest.mark.parametrize(
    "bad_timestamp", [MARKER, "2026-13-45T99:99:99", "2026-11-25T00:00:00+00:00" + "0" * 40, 42]
)
def test_normalize_previous_entry_drops_the_previous_record_for_a_bad_last_ok(bad_timestamp):
    raw = good_raw_entry(**good_previous_fields(previous_last_ok=bad_timestamp))
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry["previous_build"] is None
    assert warnings == [MALFORMED_PREVIOUS_BUILD_WARNING]
    assert MARKER not in json.dumps(entry)


# --- an unsafe set name (the key of full.json's basemaps map) --------------


@pytest.mark.parametrize("unsafe_name", ["../../evil", "a/b", "..", "", "x" * 65, f"{MARKER}/.."])
def test_normalize_previous_entry_rejects_an_unsafe_set_name(unsafe_name):
    entry, warnings = normalize_previous_entry(unsafe_name, good_raw_entry())
    assert entry is None
    assert len(warnings) == 1
    assert unsafe_name not in warnings[0] if unsafe_name else True


# --- the whole hostile entry, end to end -----------------------------------


def hostile_raw_entry() -> dict:
    """A previous-manifest entry carrying MARKER in every position review
    round 4 names, each of which must be dropped, cut or escaped away."""
    return {
        "build": "aaaa11112222",
        "read_url": PROTOMAPS_URL,
        "version": "aaaa11112222",
        "header": {
            "tile_type": "mvt",
            "tile_compression": "gzip",
            "minzoom": 0,
            "maxzoom": 10,
            "bounds": f"{MARKER}-not-a-list",
            "center": [0, 0, float("inf")],
        },
        "attribution": f"<img src=x onerror={MARKER}>Attribution",
        "license": "L" * 101 + MARKER,
        "styles": [f"../../{MARKER}", 42],
        "vector_layers": [
            MARKER,
            {"id": "x" * 500 + MARKER},
            {"id": "roads", "source": {"url": f"https://evil.example/{MARKER}"}},
            {"id": "water", "description": {"nested": MARKER}, "minzoom": True},
            {"id": "places", "fields": {"k" * 201 + MARKER: "S", "n": "v" * 250 + MARKER}},
        ],
        f"mystery-{MARKER}": MARKER,
        "previous_build": "111111111111",
        "previous_read_url": "https://example.com/old.pmtiles",
        "previous_version": "111111111111",
        "previous_header": {
            "tile_type": "mvt",
            "tile_compression": "gzip",
            "minzoom": 0,
            "maxzoom": 10,
            "bounds": [-180, -85, 180, 85],
            "center": [0, 0, 2],
        },
        "previous_last_probed": MARKER,
        "previous_last_ok": NOW_ISO,
    }


def test_normalize_previous_entry_leaves_no_marker_from_a_hostile_entry():
    entry, warnings = normalize_previous_entry("protomaps", hostile_raw_entry())
    assert entry is not None
    assert MARKER not in json.dumps(entry)
    assert all(MARKER not in warning for warning in warnings)
    assert MARKER not in json.dumps(gateway_entries_for("protomaps", entry))
    assert MARKER not in json.dumps(tilejson_from_entry("protomaps", entry))


def test_normalize_previous_entry_is_idempotent_on_a_hostile_entry():
    once, first_warnings = normalize_previous_entry("protomaps", hostile_raw_entry())
    twice, second_warnings = normalize_previous_entry("protomaps", once)
    assert json.dumps(twice, sort_keys=True) == json.dumps(once, sort_keys=True)
    assert second_warnings == []
    assert first_warnings  # the first pass did report what it dropped


def test_normalize_previous_entry_round_trips_an_entry_from_the_real_resolution_path():
    """The byte-identical round trip, against an entry the resolution code
    itself produced (not a hand-written fixture)."""
    archive = build_archive(
        tile_type=TileType.MVT,
        metadata={
            "vector_layers": [
                {"id": "roads", "fields": {"name": "String"}, "minzoom": 0, "maxzoom": 5}
            ]
        },
    )
    client = make_client(make_range_server(archive))
    cfg = single_cfg()

    async def run():
        async with client:
            return await resolve_single(
                cfg,
                previous=None,
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                styles=["protomaps-light"],
            )

    entry, _, warnings = asyncio.run(run())
    assert warnings == []
    normalized, normalize_warnings = normalize_previous_entry(cfg.name, entry)
    assert normalize_warnings == []
    assert json.dumps(normalized, sort_keys=True) == json.dumps(entry, sort_keys=True)


def test_resolve_basemaps_carry_forward_strips_a_hostile_previous_entry(tmp_path):
    """End-to-end through the resolution `build` runs: a probe failure
    carries the previous entry forward, so every value in it reaches
    full.json, gateway.json and the TileJSON -- normalized."""
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    client = make_client(lambda request: httpx.Response(404))
    config = BasemapsConfig(single=(single_cfg(),), releases=())
    previous_full = {"basemaps": {"protomaps": hostile_raw_entry()}}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    assert "protomaps" in result.full_basemaps
    serialized = json.dumps(
        [result.full_basemaps, result.gateway_basemaps, result.tilejson, result.warnings]
    )
    assert MARKER not in serialized


def test_resolve_basemaps_drops_a_previous_entry_with_a_hostile_tile_compression(tmp_path):
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir()
    client = make_client(lambda request: httpx.Response(404))
    config = BasemapsConfig(single=(single_cfg(),), releases=())
    raw = hostile_raw_entry()
    raw["header"]["tile_compression"] = f"<script>{MARKER}</script>"
    previous_full = {"basemaps": {"protomaps": raw}}

    async def run():
        async with client:
            return await resolve_basemaps(
                config,
                previous_full=previous_full,
                client=client,
                now_iso=NOW_ISO,
                styles_dir=styles_dir,
            )

    result = asyncio.run(run())
    assert result.full_basemaps == {}  # no usable previous state, probe failed
    serialized = json.dumps(
        [result.full_basemaps, result.gateway_basemaps, result.tilejson, result.warnings]
    )
    assert MARKER not in serialized
