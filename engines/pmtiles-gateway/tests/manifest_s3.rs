//! Tests the manifest's S3 path (`ManifestSource::S3`, `src/manifest.rs`)
//! offline, against a local fake S3 server (`tests/common::FakeS3`) rather
//! than a real bucket. No network beyond localhost.

mod common;

use common::{FakeS3, fake_s3_client};
use pmtiles_gateway::manifest::{ManifestSource, ManifestStore};

const BASIC: &str = r#"{
    "schema": 1,
    "generated": "g1",
    "vector": {"cat/coll": {"u": "https://example/a.pmtiles", "v": "abc123", "t": "mvt", "z": [0, 12]}},
    "basemaps": {}
}"#;

async fn store_for(server: &FakeS3) -> ManifestStore {
    let client = fake_s3_client(&server.endpoint_url()).await;
    ManifestStore::new(ManifestSource::S3 {
        client,
        bucket: "test-bucket".to_string(),
        key: "gateway.json".to_string(),
    })
}

#[tokio::test]
async fn initial_load_from_s3() {
    let server = FakeS3::start(BASIC.as_bytes().to_vec(), "\"etag1\"");
    let store = store_for(&server).await;

    store.refresh().await;
    let manifest = store.current().await.expect("manifest should have loaded");
    assert_eq!(manifest.generated, "g1");
    assert_eq!(manifest.vector["cat/coll"].v, "abc123");
}

#[tokio::test]
async fn a_304_keeps_the_manifest() {
    let server = FakeS3::start(BASIC.as_bytes().to_vec(), "\"etag1\"");
    let store = store_for(&server).await;
    store.refresh().await;
    let first = store.current().await.unwrap();

    // The server still has the same body/etag, so the conditional
    // `If-None-Match` GET should come back 304, and the manifest should not
    // be re-parsed (same `Arc`, not just equal content).
    store.refresh().await;
    let second = store.current().await.unwrap();
    assert!(
        std::sync::Arc::ptr_eq(&first, &second),
        "a 304 should leave the manifest exactly as it was"
    );
}

#[tokio::test]
async fn a_changed_body_is_picked_up() {
    let server = FakeS3::start(BASIC.as_bytes().to_vec(), "\"etag1\"");
    let store = store_for(&server).await;
    store.refresh().await;
    assert_eq!(store.current().await.unwrap().generated, "g1");

    let changed = BASIC
        .replace("\"g1\"", "\"g2\"")
        .replace("abc123", "def456");
    server.set_body(changed.into_bytes(), "\"etag2\"");

    store.refresh().await;
    let manifest = store.current().await.unwrap();
    assert_eq!(manifest.generated, "g2");
    assert_eq!(manifest.vector["cat/coll"].v, "def456");
}

#[tokio::test]
async fn a_500_keeps_the_old_manifest() {
    let server = FakeS3::start(BASIC.as_bytes().to_vec(), "\"etag1\"");
    let store = store_for(&server).await;
    store.refresh().await;
    let good = store.current().await.unwrap();

    server.set_fail(true);
    store.refresh().await;
    let still = store.current().await.unwrap();
    assert!(
        std::sync::Arc::ptr_eq(&good, &still),
        "a failed refresh must keep the previous manifest"
    );
}
