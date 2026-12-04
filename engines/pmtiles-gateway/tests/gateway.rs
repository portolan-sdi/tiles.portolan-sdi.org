//! End-to-end tests against `pmtiles_gateway::handle`, serving fixture
//! archives from a localhost range server (see `tests/common`). No network
//! beyond localhost.

mod common;

use common::*;
use http::{Method, Request, StatusCode, header};
use pmtiles_gateway::{handle, respond};
use serde_json::json;

fn req(method: Method, path: &str) -> Request<()> {
    Request::builder()
        .method(method)
        .uri(path)
        .body(())
        .unwrap()
}

fn req_with_inm(path: &str, inm: &str) -> Request<()> {
    Request::builder()
        .method(Method::GET)
        .uri(path)
        .header(header::IF_NONE_MATCH, inm)
        .body(())
        .unwrap()
}

fn header_str<'a>(resp: &'a http::Response<Vec<u8>>, name: &str) -> &'a str {
    resp.headers()
        .get(name)
        .unwrap_or_else(|| panic!("missing header {name}"))
        .to_str()
        .unwrap()
}

fn common_headers_present(resp: &http::Response<Vec<u8>>) {
    assert_eq!(header_str(resp, "access-control-allow-origin"), "*");
    assert_eq!(
        header_str(resp, "access-control-expose-headers"),
        "ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region"
    );
    assert_eq!(header_str(resp, "timing-allow-origin"), "*");
    assert_eq!(header_str(resp, "x-content-type-options"), "nosniff");
}

#[tokio::test]
async fn present_tile_mutable_policy() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1,
        "generated": "2026-01-01T00:00:00Z",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    let expected = tile_bytes(1, 0, 0);
    assert_eq!(resp.body(), &expected);
    assert_ne!(
        resp.body()[0],
        0x1f,
        "must be decompressed, not relayed gzip"
    );
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::MUTABLE_CACHE_CONTROL
    );
    assert_eq!(
        header_str(&resp, "content-type"),
        "application/vnd.mapbox-vector-tile"
    );
    assert_eq!(
        header_str(&resp, "content-length"),
        expected.len().to_string()
    );
    assert!(resp.headers().get("etag").is_some());
    assert_eq!(
        header_str(&resp, "x-portolan-build"),
        "2026-01-01T00:00:00Z"
    );
    common_headers_present(&resp);
}

#[tokio::test]
async fn gateway_region_header_is_reported_on_every_response_when_configured() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;
    let state = state.with_gateway_region(Some("eu-central-1".to_string()));

    // 200 tile.
    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(
        header_str(&resp, "x-portolan-gateway-region"),
        "eu-central-1"
    );
    assert_eq!(
        header_str(&resp, "access-control-expose-headers"),
        "ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region"
    );

    // 404 unknown key.
    let resp = handle(req(Method::GET, "/vector/nope/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
    assert_eq!(
        header_str(&resp, "x-portolan-gateway-region"),
        "eu-central-1"
    );

    // 503 no-manifest.
    let no_manifest_state =
        state_without_a_manifest().with_gateway_region(Some("eu-central-1".to_string()));
    let resp = handle(
        req(Method::GET, "/vector/anything/0/0/0.mvt"),
        &no_manifest_state,
    )
    .await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(
        header_str(&resp, "x-portolan-gateway-region"),
        "eu-central-1"
    );

    // OPTIONS.
    let resp = handle(req(Method::OPTIONS, "/vector/anything/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert_eq!(
        header_str(&resp, "x-portolan-gateway-region"),
        "eu-central-1"
    );
}

#[tokio::test]
async fn a_state_without_a_gateway_region_emits_no_such_header() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert!(
        resp.headers().get("x-portolan-gateway-region").is_none(),
        "a State with no configured region must not emit the header at all"
    );
    assert_eq!(
        header_str(&resp, "access-control-expose-headers"),
        "ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region",
        "the expose-headers list names the header even when it is not sent this time"
    );
}

#[tokio::test]
async fn present_tile_immutable_policy_for_basemaps() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1,
        "generated": "g",
        "vector": {},
        "basemaps": {"base/build1": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(
        req(Method::GET, "/basemaps/tiles/base/build1/1/0/0.mvt"),
        &state,
    )
    .await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::IMMUTABLE_CACHE_CONTROL
    );
}

#[tokio::test]
async fn pbf_is_an_alias_for_mvt() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.pbf"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), &tile_bytes(1, 0, 0));
}

#[tokio::test]
async fn png_archive_is_served_with_its_own_content_type() {
    let archive = build_png_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/raster": {"u": server.url(), "v": version, "t": "png", "z": [0, 1]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/raster/0/0/0.png"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), &tile_bytes(0, 0, 0));
    assert_eq!(header_str(&resp, "content-type"), "image/png");
}

#[tokio::test]
async fn absent_tile_is_204() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    // z3/3/3 was deliberately not added to the fixture.
    let resp = handle(req(Method::GET, "/vector/cat/coll/3/3/3.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert!(resp.body().is_empty());
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::MUTABLE_CACHE_CONTROL
    );
}

#[tokio::test]
async fn unknown_key_is_404_with_max_age_300() {
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/nope/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
    assert_eq!(header_str(&resp, "cache-control"), "public, max-age=300");
    assert_eq!(header_str(&resp, "content-type"), "application/json");
}

#[tokio::test]
async fn bad_coordinates_are_404() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    for path in [
        "/vector/cat/coll/99/0/0.mvt", // z > 30
        "/vector/cat/coll/05/0/0.mvt", // leading zero
    ] {
        let resp = handle(req(Method::GET, path), &state).await;
        assert_eq!(resp.status(), StatusCode::NOT_FOUND, "{path}");
    }
}

#[tokio::test]
async fn wrong_extension_is_404() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    // The archive is mvt; the URL asks for png.
    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.png"), &state).await;
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
}

// -- Issue #18: versioned tile paths ------------------------------------

#[tokio::test]
async fn versioned_route_with_matching_v_is_served_immutable() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version.clone(), "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let path = format!("/vector/cat/coll/{version}/1/0/0.mvt");
    let resp = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), &tile_bytes(1, 0, 0));
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::IMMUTABLE_CACHE_CONTROL,
        "a matching v gets the immutable policy, not the mutable one"
    );
}

#[tokio::test]
async fn versioned_route_with_matching_v_and_an_absent_tile_is_204_immutable() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version.clone(), "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    // z3/3/3 was deliberately not added to the fixture.
    let path = format!("/vector/cat/coll/{version}/3/3/3.mvt");
    let resp = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert!(resp.body().is_empty());
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::IMMUTABLE_CACHE_CONTROL,
        "the empty-tile 204 gets the immutable policy too, same as a 200 (design ruling 1)"
    );
}

#[tokio::test]
async fn versioned_route_with_mismatched_v_serves_mutable_not_404() {
    // Design ruling (PR #19 review, finding 1/3/4): a mismatched v must
    // never break a pasted URL. It serves the live tileset's current tile
    // under the same mutable policy the unversioned route uses, instead of
    // 404ing -- only an exact v match earns the immutable policy.
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    // Right shape, wrong value: a stale v from before a re-sync.
    let resp = handle(
        req(Method::GET, "/vector/cat/coll/aaaaaaaaaaaa/1/0/0.mvt"),
        &state,
    )
    .await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), &tile_bytes(1, 0, 0));
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::MUTABLE_CACHE_CONTROL,
        "a version mismatch serves under the mutable policy, not immutable, and never 404s"
    );
}

#[tokio::test]
async fn a_stale_v_after_a_resync_serves_the_current_tile_mutable() {
    // A realistic staleness window: the archive is resynced (a new content
    // hash becomes the live v), but a previously-shared URL still carries
    // the OLD v. Design ruling: it must serve the CURRENT tile bytes --
    // never the old ones, never an error -- under the mutable policy.
    let archive_v1 = build_mvt_archive();
    let version_v1 = archive_version(&archive_v1);
    let server = TestArchiveServer::start(archive_v1);
    let manifest_v1 = json!({
        "schema": 1, "generated": "g1",
        "vector": {"cat/coll": {"u": server.url(), "v": version_v1.clone(), "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, path) = state_from_manifest(&manifest_v1).await;

    let archive_v2 = replace_z100_tile(b"different-tile-content");
    let version_v2 = archive_version(&archive_v2);
    server.replace_bytes(archive_v2);

    let manifest_v2 = json!({
        "schema": 1, "generated": "g2",
        "vector": {"cat/coll": {"u": server.url(), "v": version_v2, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    std::fs::write(&path, serde_json::to_vec(&manifest_v2).unwrap()).unwrap();
    state.manifest.refresh().await;
    state.prune_caches().await;

    // Still using the OLD (now-stale) version token in the URL.
    let path = format!("/vector/cat/coll/{version_v1}/1/0/0.mvt");
    let resp = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(
        resp.body(),
        b"different-tile-content",
        "a stale v serves the CURRENT tile, not the old one and not an error"
    );
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::MUTABLE_CACHE_CONTROL
    );
}

#[tokio::test]
async fn versioned_shaped_path_for_a_wholly_unknown_tileset_is_an_ordinary_404() {
    // Neither "nope" (the candidate id with the version-shaped segment
    // stripped) nor "nope/aaaaaaaaaaaa" (the full, unversioned key) names a
    // live tileset, so this never commits to the versioned interpretation at
    // all (contracts §2's disambiguation rule) -- it is an ordinary unknown-
    // tileset 404, same max-age=300 as any other unknown key.
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(
        req(Method::GET, "/vector/nope/aaaaaaaaaaaa/0/0/0.mvt"),
        &state,
    )
    .await;
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
    assert_eq!(header_str(&resp, "cache-control"), "public, max-age=300");
}

#[tokio::test]
async fn the_version_candidate_wins_when_both_it_and_the_full_id_are_live() {
    // contracts §2's documented precedence: when the version-shaped segment
    // is stripped off and the remainder ("cat/coll") IS a live tileset, the
    // gateway commits to the versioned interpretation even though the full,
    // unstripped path ("cat/coll/aaaaaaaaaaaa") also happens to name a
    // distinct, real tileset of its own. Two different archives (serving
    // distinguishable tile bytes) prove which one actually answered.
    use pmtiles::{PmTilesWriter, TileCoord, TileType};
    use std::io::Cursor;

    fn build_archive_with_tile(content: &[u8]) -> Vec<u8> {
        let mut buffer = Cursor::new(Vec::new());
        let mut writer = PmTilesWriter::new(TileType::Mvt)
            .min_zoom(0)
            .max_zoom(3)
            .create(&mut buffer)
            .expect("writer should create");
        writer
            .add_tile(TileCoord::new(1, 0, 0).unwrap(), content)
            .expect("add_tile should succeed");
        writer.finalize().expect("finalize should succeed");
        buffer.into_inner()
    }

    let candidate_archive = build_archive_with_tile(b"candidate-tile");
    let candidate_version = archive_version(&candidate_archive);
    let candidate_server = TestArchiveServer::start(candidate_archive);

    let full_id_archive = build_archive_with_tile(b"full-id-tile");
    let full_id_version = archive_version(&full_id_archive);
    let full_id_server = TestArchiveServer::start(full_id_archive);

    // The request's version segment matches the CANDIDATE's own version, so
    // if precedence is right, this must serve the candidate's tile
    // immutable -- never the full id's tile under the mutable policy.
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {
            "cat/coll": {"u": candidate_server.url(), "v": candidate_version.clone(), "t": "mvt", "z": [0, 3]},
            "cat/coll/aaaaaaaaaaaa": {"u": full_id_server.url(), "v": full_id_version, "t": "mvt", "z": [0, 3]}
        },
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let path = format!("/vector/cat/coll/{candidate_version}/1/0/0.mvt");
    let resp = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(
        resp.body(),
        b"candidate-tile",
        "the version candidate must win"
    );
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::IMMUTABLE_CACHE_CONTROL,
        "served as the versioned route, not the full id's unversioned one"
    );
}

#[tokio::test]
async fn unversioned_route_keeps_todays_exact_behaviour_alongside_the_versioned_one() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version.clone(), "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::MUTABLE_CACHE_CONTROL,
        "the unversioned route is untouched by issue #18 -- still the mutable policy"
    );
}

#[tokio::test]
async fn a_version_shaped_final_id_segment_falls_back_to_the_unversioned_parse() {
    // Disambiguation rule (contracts.md §2): the segment immediately before
    // {z}/{x}/{y}.{ext} is only a version CANDIDATE. Here "aaaaaaaaaaaa" has
    // the right shape, but "cat/coll" (stripping it) is not a live tileset,
    // so the whole thing -- "cat/coll/aaaaaaaaaaaa" -- must be tried as an
    // ordinary (and here, real) unversioned tileset id instead of 404ing.
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll/aaaaaaaaaaaa": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(
        req(Method::GET, "/vector/cat/coll/aaaaaaaaaaaa/1/0/0.mvt"),
        &state,
    )
    .await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), &tile_bytes(1, 0, 0));
    assert_eq!(
        header_str(&resp, "cache-control"),
        respond::MUTABLE_CACHE_CONTROL,
        "resolved as the unversioned route, so the mutable policy applies"
    );
}

#[tokio::test]
async fn if_none_match_variants_produce_304() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let first = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    let etag = header_str(&first, "etag").to_string();

    // Strong match.
    let resp = handle(req_with_inm("/vector/cat/coll/1/0/0.mvt", &etag), &state).await;
    assert_eq!(resp.status(), StatusCode::NOT_MODIFIED);
    assert!(resp.body().is_empty());
    assert_eq!(header_str(&resp, "etag"), etag);

    // Weak-prefixed match.
    let weak = format!("W/{etag}");
    let resp = handle(req_with_inm("/vector/cat/coll/1/0/0.mvt", &weak), &state).await;
    assert_eq!(resp.status(), StatusCode::NOT_MODIFIED);

    // Wildcard.
    let resp = handle(req_with_inm("/vector/cat/coll/1/0/0.mvt", "*"), &state).await;
    assert_eq!(resp.status(), StatusCode::NOT_MODIFIED);

    // Non-matching tag: ordinary 200.
    let resp = handle(
        req_with_inm(
            "/vector/cat/coll/1/0/0.mvt",
            "\"zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz\"",
        ),
        &state,
    )
    .await;
    assert_eq!(resp.status(), StatusCode::OK);
}

#[tokio::test]
async fn head_reports_length_with_no_body() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::HEAD, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert!(resp.body().is_empty());
    assert_eq!(
        header_str(&resp, "content-length"),
        tile_bytes(1, 0, 0).len().to_string()
    );
}

#[tokio::test]
async fn options_preflight() {
    let manifest = json!({"schema": 1, "generated": "g", "vector": {}, "basemaps": {}});
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::OPTIONS, "/vector/anything/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert_eq!(
        header_str(&resp, "access-control-allow-methods"),
        "GET, HEAD, OPTIONS"
    );
    assert_eq!(
        header_str(&resp, "access-control-allow-headers"),
        "Range, If-None-Match, If-Modified-Since"
    );
    assert_eq!(header_str(&resp, "access-control-max-age"), "86400");
    common_headers_present(&resp);
}

#[tokio::test]
async fn method_not_allowed_for_other_methods() {
    let manifest = json!({"schema": 1, "generated": "g", "vector": {}, "basemaps": {}});
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::POST, "/vector/anything/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::METHOD_NOT_ALLOWED);
}

#[tokio::test]
async fn method_not_allowed_carries_the_gateway_region_header_when_configured() {
    let manifest = json!({"schema": 1, "generated": "g", "vector": {}, "basemaps": {}});
    let (state, _path) = state_from_manifest(&manifest).await;
    let state = state.with_gateway_region(Some("eu-central-1".to_string()));

    let resp = handle(req(Method::POST, "/vector/anything/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::METHOD_NOT_ALLOWED);
    assert_eq!(
        header_str(&resp, "x-portolan-gateway-region"),
        "eu-central-1"
    );
}

#[tokio::test]
async fn method_not_allowed_omits_the_gateway_region_header_when_unconfigured() {
    let manifest = json!({"schema": 1, "generated": "g", "vector": {}, "basemaps": {}});
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::POST, "/vector/anything/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::METHOD_NOT_ALLOWED);
    assert!(resp.headers().get("x-portolan-gateway-region").is_none());
}

#[tokio::test]
async fn a_nested_key_four_segments_deep_and_one_with_a_colon() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {
            "a/b/c/d": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]},
            "catalog:id": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}
        },
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/a/b/c/d/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);

    let resp = handle(req(Method::GET, "/vector/catalog:id/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
}

#[tokio::test]
async fn numeric_key_segment_directly_before_zxy() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"catalog/123": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/catalog/123/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
}

#[tokio::test]
async fn upstream_down_is_502() {
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": unreachable_addr(), "v": "000000000000", "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::BAD_GATEWAY);
    assert_eq!(header_str(&resp, "cache-control"), "no-store");
}

#[tokio::test]
async fn manifest_reload_picks_up_a_changed_version() {
    let archive_v1 = build_mvt_archive();
    let version_v1 = archive_version(&archive_v1);
    let server = TestArchiveServer::start(archive_v1);
    let manifest_v1 = json!({
        "schema": 1, "generated": "g1",
        "vector": {"cat/coll": {"u": server.url(), "v": version_v1, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, path) = state_from_manifest(&manifest_v1).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.body(), &tile_bytes(1, 0, 0));

    // A new archive version at the same URL, with different tile content —
    // which also means a different real header hash.
    let archive_v2 = replace_z100_tile(b"different-tile-content");
    let version_v2 = archive_version(&archive_v2);
    server.replace_bytes(archive_v2);

    let manifest_v2 = json!({
        "schema": 1, "generated": "g2",
        "vector": {"cat/coll": {"u": server.url(), "v": version_v2, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    std::fs::write(&path, serde_json::to_vec(&manifest_v2).unwrap()).unwrap();
    state.manifest.refresh().await;
    state.prune_caches().await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), b"different-tile-content");
    assert_eq!(header_str(&resp, "x-portolan-build"), "g2");
}

#[tokio::test]
async fn version_mismatch_is_503_then_recovers() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    // Request 0 (the initial header+root read) sees etag "v1"; every request
    // from the 1st onward (the first tile-data read, and everything after)
    // sees "v2" — simulating the archive changing underneath the first read.
    // The real bytes served never change, so the manifest's `v` (a content
    // hash) still matches; only pmtiles' own ETag-based change detection
    // should fire here.
    let server = TestArchiveServer::start_with_etags(
        archive,
        vec![Some("\"v1\"".to_string()), Some("\"v2\"".to_string())],
    );
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    // The handle this request's version lives under, before it is dropped.
    let before = state.dir_cache_handle_for_test(&server.url(), &version);

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(header_str(&resp, "cache-control"), "no-store");

    // Proves the cached directory was actually dropped (contracts §4), not
    // just that the response happened to be a 503: the handle for this
    // exact `(u, v)` is a different object after the failed request.
    let after = state.dir_cache_handle_for_test(&server.url(), &version);
    assert!(
        !std::sync::Arc::ptr_eq(before.inner(), after.inner()),
        "the directory cache entry should have been dropped"
    );

    // Recovery: every read from here on sees "v2" consistently.
    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), &tile_bytes(1, 0, 0));
}

#[tokio::test]
async fn header_version_mismatch_is_503() {
    let archive = build_mvt_archive();
    let server = TestArchiveServer::start(archive);
    // A `v` that does not match the real archive's header hash, simulating
    // the manifest going stale relative to what's actually at `u` now.
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": "000000000000", "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(header_str(&resp, "cache-control"), "no-store");
}

#[tokio::test]
async fn header_type_mismatch_is_503() {
    // The archive really is mvt, but the manifest claims png. The URL has to
    // ask for `.png` to pass the cheap pre-read check at all, so the
    // mismatch is only caught once the real header is read.
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "png", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.png"), &state).await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(header_str(&resp, "cache-control"), "no-store");
}

#[tokio::test]
async fn no_manifest_ever_loaded_is_503_on_a_well_formed_route() {
    let state = state_without_a_manifest();

    let resp = handle(req(Method::GET, "/vector/anything/0/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(header_str(&resp, "cache-control"), "no-store");
}

#[tokio::test]
async fn no_manifest_ever_loaded_is_still_404_on_a_malformed_route() {
    let state = state_without_a_manifest();

    // Missing the `.ext`, so this is not a tile route at all — a client
    // error independent of whether a manifest has ever loaded.
    let resp = handle(req(Method::GET, "/vector/anything/0/0/0"), &state).await;
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn a_non_https_archive_url_is_refused() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    // Deliberately built WITHOUT `allow_insecure_archive_urls_for_tests`, to
    // prove a plain `http://` manifest `u` is refused by default, the way
    // production always is.
    let path = write_manifest(&manifest);
    let state = pmtiles_gateway::State::new(
        pmtiles_gateway::manifest::ManifestSource::File(path),
        1,
        512,
        pmtiles_gateway::build_http_client(),
    );
    state.manifest.refresh().await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::BAD_GATEWAY);
    assert_eq!(header_str(&resp, "cache-control"), "no-store");
}

// --- A1: the initial-read (header + root directory) cache ------------------

#[tokio::test]
async fn two_tiles_of_one_archive_make_exactly_one_initial_read() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/1/1.mvt"), &state).await;
    assert_eq!(resp2.status(), StatusCode::OK);

    assert_eq!(
        server.initial_read_count(),
        1,
        "two tiles of the same archive version must share one initial read"
    );
}

#[tokio::test]
async fn disabled_header_cache_reads_the_initial_bytes_every_request() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 0).await;

    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/1/1.mvt"), &state).await;
    assert_eq!(resp2.status(), StatusCode::OK);

    assert_eq!(
        server.initial_read_count(),
        2,
        "0 must disable the cache entirely: one initial read per request"
    );
}

#[tokio::test]
async fn a_changed_v_forces_a_fresh_initial_read() {
    let archive_v1 = build_mvt_archive();
    let version_v1 = archive_version(&archive_v1);
    let server = TestArchiveServer::start_with_etags(archive_v1, vec![Some("\"c1\"".to_string())]);
    let manifest_v1 = json!({
        "schema": 1, "generated": "g1",
        "vector": {"cat/coll": {"u": server.url(), "v": version_v1, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, path) = state_from_manifest_with_header_cache(&manifest_v1, 512).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(server.initial_read_count(), 1);

    let archive_v2 = replace_z100_tile(b"different-tile-content");
    let version_v2 = archive_version(&archive_v2);
    server.replace_bytes(archive_v2);
    let manifest_v2 = json!({
        "schema": 1, "generated": "g2",
        "vector": {"cat/coll": {"u": server.url(), "v": version_v2, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    std::fs::write(&path, serde_json::to_vec(&manifest_v2).unwrap()).unwrap();
    state.manifest.refresh().await;
    state.prune_caches().await;

    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp2.status(), StatusCode::OK);
    assert_eq!(resp2.body(), b"different-tile-content");
    assert_eq!(
        server.initial_read_count(),
        2,
        "a new v is a different cache key: it must not reuse v1's cached entry"
    );
}

// --- Fix round 1: the "cache-served attempt must be validated, or retry
// uncached" invariant (R1, R2, R3) -------------------------------------------

#[tokio::test]
async fn r2_a_validator_only_change_is_served_normally_via_an_uncached_retry() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"orig\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    // Request 1: an ordinary successful read; caches (bytes, "orig").
    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    assert_eq!(server.initial_read_count(), 1);
    assert!(state.header_cache_has_entry_for_test(&server.url(), &version));

    // The publisher's validator changes (e.g. a re-upload with byte-
    // identical content) without the archive's actual content changing.
    server.set_etag("\"changed\"");

    // Request 2: the cache-served attempt's tile-data read sees "changed"
    // against the stored "orig" -> `SourceModified` -> both caches
    // dropped -> the fix-round-1 invariant forces exactly ONE uncached
    // retry, whose own fresh header read and tile read both see "changed"
    // consistently, so it succeeds normally. A validator quirk must not
    // fail the client (the ruling's R2) the way the pre-fix-round code did.
    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(
        resp2.status(),
        StatusCode::OK,
        "a validator-only change must be served normally via the retry"
    );
    assert_eq!(resp2.body(), &tile_bytes(1, 0, 0));
    assert_eq!(
        server.initial_read_count(),
        2,
        "the retry performs exactly one fresh initial read"
    );
    assert!(
        header_str(&resp2, "server-timing").contains("retry;desc=\"1\""),
        "{}",
        header_str(&resp2, "server-timing")
    );
    assert!(
        state.header_cache_has_entry_for_test(&server.url(), &version),
        "the retry's successful read should be cached again"
    );

    // Request 3: the retry's fresh entry is warm; no new initial read.
    let resp3 = handle(req(Method::GET, "/vector/cat/coll/1/1/1.mvt"), &state).await;
    assert_eq!(resp3.status(), StatusCode::OK);
    assert_eq!(server.initial_read_count(), 2);
}

#[tokio::test]
async fn r2_a_real_replacement_the_manifest_has_not_caught_up_to_still_answers_503() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"orig\"".to_string())]);
    // The manifest's `v` is the OLD version and is never updated below,
    // simulating a sync job that has not caught up with a genuine republish
    // yet.
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    assert_eq!(server.initial_read_count(), 1);

    // A genuine republish: different tile content (so a different real
    // header hash too) and a new validator.
    let replaced = replace_z100_tile(b"different-tile-content");
    server.replace_bytes(replaced);
    server.set_etag("\"replaced\"");

    // Request 2: the cache-served attempt's tile read sees the changed
    // validator -> `SourceModified` -> both caches dropped -> one uncached
    // retry. The retry's own fresh header read now hashes to a DIFFERENT
    // value than the (stale) manifest `v` -> `VersionDrift` -> 503, exactly
    // as the gateway answers a stale manifest today.
    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp2.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(header_str(&resp2, "cache-control"), "no-store");
    assert!(!state.header_cache_has_entry_for_test(&server.url(), &version));
}

#[tokio::test]
async fn r1_a_later_read_without_a_validator_forces_an_uncached_retry() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    // Request 1's reads (header idx0, tile idx1) are both validated, so it
    // stores normally (fix round 3 H1's store rule). Request 2's header is
    // then cache-served; its later (tile-data) read (idx2) gets no
    // validator at all — a host that behaves on the first request and
    // omits it later.
    let server = TestArchiveServer::start_with_etags(
        archive,
        vec![Some("\"e1\"".to_string()), Some("\"e1\"".to_string()), None],
    );
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    assert_eq!(server.initial_read_count(), 1);
    assert!(
        state.header_cache_has_entry_for_test(&server.url(), &version),
        "request 1 was fully validated and must have stored"
    );

    // Request 2: the cache-served attempt's later (tile-data) read comes
    // back with no validator at all, so the crate's own comparison is
    // silently skipped — nothing actually validated the cached header.
    // R1 must force an uncached retry rather than trust it.
    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(
        resp2.status(),
        StatusCode::OK,
        "a missing validator on a later read must not silently trust the cached header"
    );
    assert_eq!(resp2.body(), &tile_bytes(1, 0, 0));
    assert_eq!(
        server.initial_read_count(),
        2,
        "R1 must force an uncached retry (a second real initial read)"
    );
    assert!(
        header_str(&resp2, "server-timing").contains("retry;desc=\"1\""),
        "{}",
        header_str(&resp2, "server-timing")
    );
}

#[tokio::test]
async fn r3_zero_upstream_reads_forces_an_uncached_retry() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    // Request 1: a present tile, to populate the header cache.
    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    assert_eq!(server.initial_read_count(), 1);

    // Request 2: an absent coordinate (z3/3/3 was deliberately never
    // added). With a cache-served header, the root directory alone (part
    // of the cached bytes) proves absence -- zero backend reads happen
    // this request -- so nothing validated the cached header. R3 must
    // force an uncached retry even though the outcome is just a 204.
    let resp2 = handle(req(Method::GET, "/vector/cat/coll/3/3/3.mvt"), &state).await;
    assert_eq!(resp2.status(), StatusCode::NO_CONTENT);
    assert_eq!(
        server.initial_read_count(),
        2,
        "R3 must force an uncached retry even for a 204"
    );
    assert!(
        header_str(&resp2, "server-timing").contains("retry;desc=\"1\""),
        "{}",
        header_str(&resp2, "server-timing")
    );
}

#[tokio::test]
async fn a_header_hash_mismatch_is_never_cached() {
    let archive = build_mvt_archive();
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": "000000000000", "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert!(
        !state.header_cache_has_entry_for_test(&server.url(), "000000000000"),
        "a read that fails the header-hash check must never be cached"
    );
}

#[tokio::test]
async fn a_tile_type_mismatch_is_never_cached() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "png", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.png"), &state).await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert!(!state.header_cache_has_entry_for_test(&server.url(), &version));
}

#[tokio::test]
async fn no_upstream_validator_is_never_cached() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    // No `start_with_etags`: this server never sends an ETag or Last-Modified.
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    assert!(!state.header_cache_has_entry_for_test(&server.url(), &version));

    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/1/1.mvt"), &state).await;
    assert_eq!(resp2.status(), StatusCode::OK);
    assert_eq!(
        server.initial_read_count(),
        2,
        "with no validator to compare later reads against, nothing may be cached"
    );
}

// --- A2: per-read timings (`Server-Timing`) ---------------------------------

#[tokio::test]
async fn server_timing_is_present_and_well_formed_on_a_tile_response() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    let value = header_str(&resp, "server-timing");
    let re = regex_lite::Regex::new(
        r#"^hdr;dur=\d+(\.\d)?(;desc="hit")?, leaf;dur=\d+(\.\d)?;desc="\d+", (tile;dur=\d+(\.\d)?, )?(dec;dur=\d+(\.\d)?, )?total;dur=\d+(\.\d)?$"#,
    )
    .unwrap();
    assert!(re.is_match(value), "{value}");
}

#[tokio::test]
async fn server_timing_reports_hdr_hit_on_the_second_request() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let first = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(first.status(), StatusCode::OK);
    assert!(!header_str(&first, "server-timing").contains("desc=\"hit\""));

    let second = handle(req(Method::GET, "/vector/cat/coll/1/1/1.mvt"), &state).await;
    assert_eq!(second.status(), StatusCode::OK);
    let value = header_str(&second, "server-timing");
    assert!(value.starts_with("hdr;dur=0;desc=\"hit\""), "{value}");
}

#[tokio::test]
async fn server_timing_never_leaks_the_archive_url_or_tileset_id() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    let value = header_str(&resp, "server-timing");
    assert!(!value.contains("cat"));
    assert!(!value.contains("http"));
    assert!(!value.contains(&version));
    assert!(
        value
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "._;=\", ".contains(c)),
        "{value}"
    );
}

/// Rebuild the fixture archive with z1/0/0's content replaced, so a test can
/// tell two archive "versions" apart by tile content (and so by header hash).
fn replace_z100_tile(new_z100: &[u8]) -> Vec<u8> {
    use pmtiles::{PmTilesWriter, TileCoord, TileType};
    use std::io::Cursor;

    let mut buffer = Cursor::new(Vec::new());
    let mut writer = PmTilesWriter::new(TileType::Mvt)
        .min_zoom(0)
        .max_zoom(3)
        .create(&mut buffer)
        .unwrap();
    for (z, x, y) in [(0u8, 0u32, 0u32), (1, 1, 1), (2, 1, 1), (3, 2, 2)] {
        writer
            .add_tile(TileCoord::new(z, x, y).unwrap(), &tile_bytes(z, x, y))
            .unwrap();
    }
    writer
        .add_tile(TileCoord::new(1, 0, 0).unwrap(), new_z100)
        .unwrap();
    writer.finalize().unwrap();
    buffer.into_inner()
}

// --- Fix round 2: G1 (any error on a cache-served attempt disqualifies
// it, not just `SourceModified`) and G2 (the retry must not reuse a
// leaf-directory handle populated under now-suspect state) -----------------

/// Path for `leafy_tile_coord(0)` under `cat/coll`, and a sanity check that
/// the fixture really has a leaf level and that this specific tile really
/// resolves through one (fix round 2: "verify ... assert on the harness's
/// recorded request ranges, not on assumption").
fn leafy_tile0_path_after_proving_a_real_leaf(archive: &[u8]) -> String {
    assert!(
        leaf_directory_length(archive) > 0,
        "fixture must have a real leaf-directory level"
    );
    let (z, x, y) = leafy_tile_coord(0);
    format!("/vector/cat/coll/{z}/{x}/{y}.mvt")
}

#[tokio::test]
async fn fixture_tile_0_resolves_through_a_real_leaf_fetch() {
    let archive = build_mvt_archive_with_leaves();
    let path = leafy_tile0_path_after_proving_a_real_leaf(&archive);
    let version = archive_version(&archive);
    let server = TestArchiveServer::start(archive);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 20]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.body(), &leafy_tile_bytes(0));
    // header (offset 0), a leaf-directory read, and the tile-data read:
    // three distinct, non-zero-offset-after-the-first requests.
    let starts = server.request_starts();
    assert_eq!(starts.len(), 3, "{starts:?}");
    assert_eq!(starts[0], 0, "{starts:?}");
    assert_ne!(
        starts[1], 0,
        "the leaf read must be a real, separate request: {starts:?}"
    );
}

#[tokio::test]
// This is a REGRESSION test (observable outcome), not proof of G1 itself:
// here the failing read is the attempt's *first* later read (both header
// and leaf come from cache/warm cache), so `other_reads` is still empty
// when it errors and round-1's R3 path alone already forces the retry,
// coincidentally independent of G1's `is_ok()` term. H2 (fix round 3) adds
// the test that actually discriminates G1: a status error AFTER an
// earlier validated network read in the same attempt.
async fn g1a_regression_a_status_error_after_a_cache_hit_still_answers_version_drift() {
    let archive = build_mvt_archive_with_leaves();
    let path = leafy_tile0_path_after_proving_a_real_leaf(&archive);
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"v1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 20]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    // Request 1: caches the header; warms the leaf-directory cache for
    // this tile's leaf.
    let resp1 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    assert!(state.header_cache_has_entry_for_test(&server.url(), &version));

    // Replaced by a much SHORTER archive (different header bytes, a new
    // validator); the manifest's `v` is not updated (a stale sync).
    let shorter = build_mvt_archive();
    server.replace_bytes(shorter);
    server.set_etag("\"v2\"");

    // Request 2: the cache-served header + warm leaf point past the new,
    // shorter archive's end -> the test server answers an error status for
    // the out-of-range range -> the attempt is discarded (R3: no later read
    // ever succeeded), drops both caches, and retries uncached with a
    // FRESH leaf handle (G2). The retry's fresh header hash now mismatches
    // the (stale) manifest `v` -> `VersionDrift` -> 503, exactly as the
    // gateway answers a stale manifest today -- not a 502.
    let resp2 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(
        resp2.status(),
        StatusCode::SERVICE_UNAVAILABLE,
        "must be 503 version-drift, not 502"
    );
    assert_eq!(header_str(&resp2, "cache-control"), "no-store");
    assert!(
        header_str(&resp2, "server-timing").contains("retry;desc=\"1\""),
        "{}",
        header_str(&resp2, "server-timing")
    );
    assert!(!state.header_cache_has_entry_for_test(&server.url(), &version));
}

#[tokio::test]
async fn h2_a_status_error_after_an_earlier_validated_network_read_in_the_same_attempt() {
    // The literal original G1 sequence the review named: a non-
    // `SourceModified` upstream status error AFTER an earlier validated
    // NETWORK read (not served from cache) within the same cache-served
    // attempt. g1a/g1b's errors both happen on the attempt's very first
    // later read, leaving `other_reads` empty and so already caught by
    // R3 alone; this one must be caught by G1's `is_ok()` term specifically.
    let archive = build_mvt_archive_with_leaves();
    let x_path = leafy_tile0_path_after_proving_a_real_leaf(&archive);
    let (yz, yx, yy) = leafy_tile_coord(1);
    let y_path = format!("/vector/cat/coll/{yz}/{yx}/{yy}.mvt");
    let version = archive_version(&archive);

    // Discover Y's tile-data byte range on a disposable server/state, so
    // the real test below does not hardcode a byte offset that depends on
    // the fixture's internal layout -- and confirm it resolves through a
    // DIFFERENT leaf than X (tile 0), which the real test's step 1 alone
    // will warm.
    let discovery_server = TestArchiveServer::start(archive.clone());
    let discovery_manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": discovery_server.url(), "v": version.clone(), "t": "mvt", "z": [0, 20]}},
        "basemaps": {}
    });
    let (discovery_state, _path) = state_from_manifest(&discovery_manifest).await;
    let discovery_resp = handle(req(Method::GET, &y_path), &discovery_state).await;
    assert_eq!(discovery_resp.status(), StatusCode::OK);
    let discovery_ranges = discovery_server.request_ranges();
    assert_eq!(discovery_ranges.len(), 3, "{discovery_ranges:?}"); // header, leaf, tile
    let (y_leaf_start, _) = discovery_ranges[1];
    let (y_tile_start, _) = discovery_ranges[2];

    // The real test, on its own server/state.
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"v1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 20]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    // Request 1: X. Caches the header; warms the leaf-directory cache for
    // X's leaf only.
    let resp1 = handle(req(Method::GET, &x_path), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    let x_leaf_start = server.request_ranges()[1].0;
    assert_ne!(
        x_leaf_start, y_leaf_start,
        "X and Y must resolve through DIFFERENT leaves, or this test proves nothing"
    );

    // Y's tile-data offset specifically fails with a status error (`416`,
    // what a real object store answers for a range past its current
    // length); Y's leaf directory, at a different offset, is untouched and
    // still answers the SAME validator as the header cache's -- no
    // `SourceModified` here, a pure status error.
    server.fail_range_starting_at(y_tile_start);

    // Request 2: Y. Its header is cache-served (hit). Its leaf is NOT yet
    // warm (different from X's), so it goes to the network for real and
    // validates normally. Only THEN does the tile read fail with a status
    // error -- G1's `is_ok()` term must still discard this attempt (R1/R3
    // do not apply: a later read DID happen and DID carry a validator) and
    // take the uncached retry.
    let resp2 = handle(req(Method::GET, &y_path), &state).await;
    let ranges_after_2 = server.request_ranges();
    // Request 1 (3) + request 2's cache-served attempt: Y's leaf (network,
    // validated) then Y's tile (fails) = 2 more, then the retry's own
    // header, leaf, tile = 3 more.
    assert_eq!(ranges_after_2.len(), 8, "{ranges_after_2:?}");
    let (attempt_leaf_start, _) = ranges_after_2[3];
    let (attempt_tile_start, _) = ranges_after_2[4];
    assert_eq!(
        attempt_leaf_start, y_leaf_start,
        "the validated leaf read must come before the failing read: {ranges_after_2:?}"
    );
    assert_eq!(attempt_tile_start, y_tile_start, "{ranges_after_2:?}");
    assert!(
        header_str(&resp2, "server-timing").contains("retry;desc=\"1\""),
        "{}",
        header_str(&resp2, "server-timing")
    );
    // `fail_range_starting_at` is a standing fault at that one byte offset
    // (the archive itself is never modified), so the retry's own fresh
    // tile read for Y fails there too -- a persistent failure, correctly
    // reported as 502 "archive unreadable" once the retry has also failed,
    // not a false 200. The point under test is that the FIRST (cache-
    // served) attempt was discarded rather than answered directly as a
    // 502 without ever trying the retry.
    assert_eq!(resp2.status(), StatusCode::BAD_GATEWAY);
}

#[tokio::test]
async fn g1b_a_decompression_error_on_a_cache_served_attempt_also_discards_and_retries() {
    let archive = build_mvt_archive_with_leaves();
    let path = leafy_tile0_path_after_proving_a_real_leaf(&archive);
    let version = archive_version(&archive);
    // A constant, never-changing validator: this case must discard and
    // retry even though nothing about the validator is ever wrong.
    let server =
        TestArchiveServer::start_with_etags(archive.clone(), vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 20]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    let ranges_after_request_1 = server.request_ranges();
    assert_eq!(
        ranges_after_request_1.len(),
        3,
        "{ranges_after_request_1:?}"
    );
    let (tile_start, tile_end) = ranges_after_request_1[2];

    // Corrupt EXACTLY the tile-data bytes request 1 read (same length, so
    // no other offset in the archive shifts) with bytes that cannot
    // decompress -- a non-status error kind.
    let mut corrupted = archive;
    for b in &mut corrupted[tile_start as usize..=tile_end as usize] {
        *b = 0xFF;
    }
    server.replace_bytes(corrupted);

    // Request 2: the cache-served attempt's tile read gets the SAME
    // validator (no `SourceModified`) but the bytes now fail to
    // decompress -- G1's "any error, whatever its kind" still discards the
    // attempt, drops both caches, and retries with a fresh leaf handle.
    // The retry reads the exact same (still corrupted) bytes, so it fails
    // the same way for real -- 502, not a false 200.
    let resp2 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp2.status(), StatusCode::BAD_GATEWAY);
    assert_eq!(header_str(&resp2, "cache-control"), "no-store");
    assert!(
        header_str(&resp2, "server-timing").contains("retry;desc=\"1\""),
        "{}",
        header_str(&resp2, "server-timing")
    );
}

#[tokio::test]
async fn g2_the_retry_fetches_its_own_fresh_leaf_directory_read() {
    let archive = build_mvt_archive_with_leaves();
    let path = leafy_tile0_path_after_proving_a_real_leaf(&archive);
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"orig\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 20]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    let starts_after_1 = server.request_starts();
    assert_eq!(starts_after_1.len(), 3, "{starts_after_1:?}"); // header, leaf, tile

    // A validator-only change (no content change): the cache-served
    // attempt's tile read sees a different validator -> `SourceModified`
    // -> discard, drop both caches, retry.
    server.set_etag("\"changed\"");
    let resp2 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(
        resp2.status(),
        StatusCode::OK,
        "a validator-only change must be served normally"
    );
    assert_eq!(resp2.body(), &leafy_tile_bytes(0));

    // G2: the retry must issue its OWN leaf-directory read rather than
    // reusing the pre-retry handle -- proven by a second range starting at
    // the same leaf offset the first request used, not by assumption.
    // Request 1: header, leaf, tile (indices 0-2). Request 2's cache-served
    // attempt: header and leaf both come from the warm cache (no network),
    // so its only network read is the tile read that detects
    // `SourceModified` (index 3). The retry then makes its own fresh
    // header, leaf, and tile reads (indices 4-6).
    let all_ranges = server.request_ranges();
    assert_eq!(
        all_ranges.len(),
        7,
        "request 1's 3 reads + the cache-served attempt's 1 failing read + the retry's 3 reads: {all_ranges:?}"
    );
    let first_leaf_start = all_ranges[1].0;
    let retry_leaf_start = all_ranges[5].0;
    assert_eq!(
        retry_leaf_start, first_leaf_start,
        "same leaf offset in this archive, but it must be a genuinely NEW request, not a cache reuse: {all_ranges:?}"
    );
}

#[tokio::test]
async fn an_error_on_a_non_cache_served_attempt_never_retries() {
    // Every request here is a fresh miss (header cache starts empty and
    // stays empty, since nothing upstream ever gives a validator) -- an
    // error must be returned exactly as it is today, with no retry.
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": unreachable_addr(), "v": "000000000000", "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest(&manifest).await;

    let resp = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::BAD_GATEWAY);
    let value = header_str(&resp, "server-timing");
    assert!(!value.contains("retry"), "{value}");
}

#[tokio::test]
async fn the_retry_happens_at_most_once_even_when_it_also_errors() {
    let archive = build_mvt_archive_with_leaves();
    let path = leafy_tile0_path_after_proving_a_real_leaf(&archive);
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"orig\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 20]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    let requests_after_1 = server.request_starts().len();

    // Replace with a shorter archive AND make the server fail every
    // request from here on (a persistent failure, so the retry itself
    // also errors): the cache-served attempt errors (G1 discards it), the
    // one retry is made and ALSO fails -- there must be no third attempt.
    let shorter = build_mvt_archive();
    server.replace_bytes(shorter);
    server.set_etag("\"v2\"");
    server.fail_every_request();

    let resp2 = handle(req(Method::GET, &path), &state).await;
    assert_eq!(resp2.status(), StatusCode::BAD_GATEWAY);
    let requests_after_2 = server.request_starts().len();
    // Exactly one more request than if no retry happened at all: the
    // cache-served attempt's single failing tile read, consuming the
    // retry's one allowed real header read before THAT also fails. Either
    // way, this must not be unbounded -- a tight, small constant.
    assert!(
        requests_after_2 - requests_after_1 <= 2,
        "requests_after_1={requests_after_1} requests_after_2={requests_after_2}"
    );
}

// --- Fix round 3 H1: storing requires every later read to carry a
// validator, and an R1 discard drops only the header cache -------------

#[tokio::test]
async fn h1_a_host_that_never_validates_later_reads_is_never_cached() {
    // Validator present on the very first read only; every read after that
    // (any request, any later read) gets none at all.
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server =
        TestArchiveServer::start_with_etags(archive, vec![Some("\"only-once\"".to_string()), None]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    // Three requests for three different tiles: each must be a plain
    // fresh miss (one initial read, no `retry` token) -- the archive must
    // never get cached at all, so there is nothing to discard-and-retry
    // from.
    for (z, x, y) in [(1u8, 0u32, 0u32), (1, 1, 1), (2, 1, 1)] {
        let path = format!("/vector/cat/coll/{z}/{x}/{y}.mvt");
        let resp = handle(req(Method::GET, &path), &state).await;
        assert_eq!(resp.status(), StatusCode::OK, "{path}");
        let value = header_str(&resp, "server-timing");
        assert!(!value.contains("retry"), "{path}: {value}");
    }
    assert_eq!(
        server.initial_read_count(),
        3,
        "one initial read per request -- never cached, never re-fetched twice"
    );
    assert!(!state.header_cache_has_entry_for_test(&server.url(), &version));
}

#[tokio::test]
async fn h1_a_host_that_omits_a_validator_once_is_cached_once_it_behaves() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    // Request 1: header (idx0) validated, tile (idx1) not -> must not
    // store. Request 2: header (idx2) and tile (idx3) both validated ->
    // must store. Request 3: cache-served; its only read (idx4) is
    // validated too -> a hit, no retry.
    let server = TestArchiveServer::start_with_etags(
        archive,
        vec![
            Some("\"v1\"".to_string()),
            None,
            Some("\"v1\"".to_string()),
            Some("\"v1\"".to_string()),
            Some("\"v1\"".to_string()),
        ],
    );
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    let resp1 = handle(req(Method::GET, "/vector/cat/coll/1/0/0.mvt"), &state).await;
    assert_eq!(resp1.status(), StatusCode::OK);
    assert!(
        !state.header_cache_has_entry_for_test(&server.url(), &version),
        "request 1's own later read lacked a validator -- must not store"
    );

    let resp2 = handle(req(Method::GET, "/vector/cat/coll/1/1/1.mvt"), &state).await;
    assert_eq!(resp2.status(), StatusCode::OK);
    assert!(
        state.header_cache_has_entry_for_test(&server.url(), &version),
        "request 2's own later read WAS validated -- must store"
    );
    assert_eq!(
        server.initial_read_count(),
        2,
        "requests 1 and 2 are both fresh misses"
    );

    let resp3 = handle(req(Method::GET, "/vector/cat/coll/2/1/1.mvt"), &state).await;
    assert_eq!(resp3.status(), StatusCode::OK);
    assert!(
        header_str(&resp3, "server-timing").starts_with("hdr;dur=0;desc=\"hit\""),
        "{}",
        header_str(&resp3, "server-timing")
    );
    assert_eq!(
        server.initial_read_count(),
        2,
        "request 3 must reuse the entry request 2 stored, not re-read"
    );
}

#[tokio::test]
async fn h1_zero_later_reads_never_stores_even_with_a_validator() {
    let archive = build_mvt_archive();
    let version = archive_version(&archive);
    let server = TestArchiveServer::start_with_etags(archive, vec![Some("\"c1\"".to_string())]);
    let manifest = json!({
        "schema": 1, "generated": "g",
        "vector": {"cat/coll": {"u": server.url(), "v": version, "t": "mvt", "z": [0, 3]}},
        "basemaps": {}
    });
    let (state, _path) = state_from_manifest_with_header_cache(&manifest, 512).await;

    // z3/3/3 was deliberately never added; absence is resolved purely from
    // the root directory held in the just-read header, so this attempt
    // makes zero later reads.
    let resp = handle(req(Method::GET, "/vector/cat/coll/3/3/3.mvt"), &state).await;
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert!(
        !state.header_cache_has_entry_for_test(&server.url(), &version),
        "an attempt with zero later reads must not store, even though its initial read had a validator"
    );
}
