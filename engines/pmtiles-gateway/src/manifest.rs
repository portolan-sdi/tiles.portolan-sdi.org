//! The gateway manifest (contracts §3): `manifest/gateway.json`.
//!
//! Loaded at cold start and refreshed in the background. This module only
//! implements the fetch-and-parse primitive (`ManifestStore::refresh`); the
//! "at most every 60 s" cadence is the caller's job (see `src/bin/lambda.rs`
//! and `src/bin/local.rs`), so that it stays off the request path and tests
//! can drive a refresh at exactly the moment they need to, rather than
//! waiting on a timer.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::SystemTime;

use serde::Deserialize;
use tokio::sync::RwLock;

/// Highest `schema` value this gateway understands (contracts §3).
pub const SUPPORTED_SCHEMA: u64 = 1;

/// One tileset or basemap build entry (contracts §3).
///
/// Unknown entry keys are ignored for forward compatibility: this struct only
/// names the fields the gateway uses, and `serde` drops anything else by
/// default (no `deny_unknown_fields`).
#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
pub struct Entry {
    /// HTTPS archive URL, range-request capable.
    pub u: String,
    /// Version token: first 12 hex characters of a SHA-256 over the archive's
    /// fixed header.
    pub v: String,
    /// Tile type: `mvt`, `png`, `jpg`, `webp`, `avif`.
    pub t: String,
    /// `[minzoom, maxzoom]`, if present.
    #[serde(default)]
    pub z: Option<[u8; 2]>,
}

/// `manifest/gateway.json` (contracts §3).
#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
pub struct Manifest {
    pub schema: u64,
    #[serde(default)]
    pub generated: String,
    #[serde(default)]
    pub vector: HashMap<String, Entry>,
    #[serde(default)]
    pub basemaps: HashMap<String, Entry>,
}

/// Where the manifest comes from (contracts §3).
pub enum ManifestSource {
    /// `MANIFEST_PATH`: a local file, used in development and tests.
    File(PathBuf),
    /// `MANIFEST_BUCKET` + `MANIFEST_KEY`: an S3 object, used in Lambda.
    S3 {
        client: aws_sdk_s3::Client,
        bucket: String,
        key: String,
    },
}

/// The manifest currently in effect, plus whatever lets the next refresh be a
/// conditional request.
struct Loaded {
    manifest: Arc<Manifest>,
    etag: Option<String>,
    mtime: Option<SystemTime>,
}

/// Holds the current manifest (if any has ever loaded) and knows how to
/// refresh it.
///
/// With no manifest ever loaded, `current()` returns `None` — the caller's
/// cue to answer every request with a 503 (contracts §4).
pub struct ManifestStore {
    source: ManifestSource,
    loaded: RwLock<Option<Loaded>>,
}

impl ManifestStore {
    pub fn new(source: ManifestSource) -> Self {
        Self {
            source,
            loaded: RwLock::new(None),
        }
    }

    /// The manifest currently in effect, or `None` if none has ever loaded
    /// successfully.
    pub async fn current(&self) -> Option<Arc<Manifest>> {
        self.loaded
            .read()
            .await
            .as_ref()
            .map(|l| l.manifest.clone())
    }

    /// Attempt to (re)load the manifest right now.
    ///
    /// A conditional request is used where the source supports one (S3
    /// `If-None-Match`, a local file's mtime): an unchanged source leaves the
    /// current manifest in place without re-parsing it. Any failure —
    /// unreachable source, invalid JSON, an unsupported `schema` — is logged
    /// and leaves the previous manifest (if any) in place, per contracts §3.
    pub async fn refresh(&self) {
        match self.fetch().await {
            Ok(Some(loaded)) => {
                *self.loaded.write().await = Some(loaded);
            }
            Ok(None) => {
                // Not modified: nothing to do.
            }
            Err(err) => {
                tracing::error!(
                    event = "manifest_refresh_failed",
                    error = %err,
                    "manifest refresh failed; keeping the previous manifest"
                );
            }
        }
    }

    async fn fetch(&self) -> Result<Option<Loaded>, String> {
        match &self.source {
            ManifestSource::File(path) => self.fetch_file(path).await,
            ManifestSource::S3 {
                client,
                bucket,
                key,
            } => self.fetch_s3(client, bucket, key).await,
        }
    }

    async fn fetch_file(&self, path: &PathBuf) -> Result<Option<Loaded>, String> {
        let metadata = tokio::fs::metadata(path)
            .await
            .map_err(|e| format!("stat {}: {e}", path.display()))?;
        let mtime = metadata.modified().ok();

        if let (Some(mtime), Some(previous)) = (mtime, self.loaded.read().await.as_ref())
            && previous.mtime == Some(mtime)
        {
            return Ok(None);
        }

        let bytes = tokio::fs::read(path)
            .await
            .map_err(|e| format!("read {}: {e}", path.display()))?;
        let manifest = parse_manifest(&bytes)?;
        Ok(Some(Loaded {
            manifest: Arc::new(manifest),
            etag: None,
            mtime,
        }))
    }

    async fn fetch_s3(
        &self,
        client: &aws_sdk_s3::Client,
        bucket: &str,
        key: &str,
    ) -> Result<Option<Loaded>, String> {
        let previous_etag = self
            .loaded
            .read()
            .await
            .as_ref()
            .and_then(|l| l.etag.clone());

        let mut req = client.get_object().bucket(bucket).key(key);
        if let Some(etag) = &previous_etag {
            req = req.if_none_match(etag);
        }

        match req.send().await {
            Ok(output) => {
                let etag = output.e_tag().map(str::to_string);
                let bytes = output
                    .body
                    .collect()
                    .await
                    .map_err(|e| format!("read s3://{bucket}/{key} body: {e}"))?
                    .into_bytes();
                let manifest = parse_manifest(&bytes)?;
                Ok(Some(Loaded {
                    manifest: Arc::new(manifest),
                    etag,
                    mtime: None,
                }))
            }
            Err(err) => {
                // A 304 from the conditional `If-None-Match` surfaces as an
                // error (S3 has no body to deserialize for it), but the raw
                // status is still on the error regardless of how the SDK
                // classified it. Checking that, rather than matching a named
                // error variant, is what makes this correct independent of
                // whether the SDK models "not modified" as its own variant.
                if err.raw_response().map(|r| r.status().as_u16()) == Some(304) {
                    Ok(None)
                } else {
                    Err(format!("get s3://{bucket}/{key}: {err}"))
                }
            }
        }
    }
}

/// Parse and validate a manifest document.
fn parse_manifest(bytes: &[u8]) -> Result<Manifest, String> {
    let manifest: Manifest =
        serde_json::from_slice(bytes).map_err(|e| format!("invalid manifest JSON: {e}"))?;
    if manifest.schema > SUPPORTED_SCHEMA {
        return Err(format!(
            "manifest schema {} is newer than the {SUPPORTED_SCHEMA} this build supports",
            manifest.schema
        ));
    }
    Ok(manifest)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn write_manifest(dir: &tempfile_dir::TempDir, json: &str) -> PathBuf {
        let path = dir.path().join("gateway.json");
        let mut f = std::fs::File::create(&path).unwrap();
        f.write_all(json.as_bytes()).unwrap();
        path
    }

    // Minimal stand-in for `tempfile` (not a dependency): a directory removed
    // on drop, which is all these tests need.
    mod tempfile_dir {
        use std::path::{Path, PathBuf};
        use std::sync::atomic::{AtomicU64, Ordering};

        static COUNTER: AtomicU64 = AtomicU64::new(0);

        pub struct TempDir(PathBuf);

        impl TempDir {
            pub fn new() -> Self {
                let n = COUNTER.fetch_add(1, Ordering::Relaxed);
                let mut path = std::env::temp_dir();
                path.push(format!("pmtiles-gateway-test-{}-{n}", std::process::id()));
                std::fs::create_dir_all(&path).unwrap();
                Self(path)
            }

            pub fn path(&self) -> &Path {
                &self.0
            }
        }

        impl Drop for TempDir {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
    }

    const BASIC: &str = r#"{
        "schema": 1,
        "generated": "2026-11-25T00:00:00Z",
        "vector": {
            "cat/coll": {"u": "https://example/a.pmtiles", "v": "abc123", "t": "mvt", "z": [0, 12]}
        },
        "basemaps": {}
    }"#;

    #[tokio::test]
    async fn loads_from_a_file() {
        let dir = tempfile_dir::TempDir::new();
        let path = write_manifest(&dir, BASIC);
        let store = ManifestStore::new(ManifestSource::File(path));
        assert!(store.current().await.is_none());
        store.refresh().await;
        let m = store.current().await.expect("manifest should have loaded");
        assert_eq!(m.schema, 1);
        assert_eq!(m.vector["cat/coll"].v, "abc123");
    }

    #[tokio::test]
    async fn unchanged_mtime_is_not_reparsed() {
        let dir = tempfile_dir::TempDir::new();
        let path = write_manifest(&dir, BASIC);
        let store = ManifestStore::new(ManifestSource::File(path));
        store.refresh().await;
        let first = store.current().await.unwrap();
        // Refresh again without touching the file: should be a no-op (same
        // Arc instance, not just equal content).
        store.refresh().await;
        let second = store.current().await.unwrap();
        assert!(Arc::ptr_eq(&first, &second));
    }

    #[tokio::test]
    async fn a_missing_file_keeps_no_manifest() {
        let dir = tempfile_dir::TempDir::new();
        let store = ManifestStore::new(ManifestSource::File(dir.path().join("missing.json")));
        store.refresh().await;
        assert!(store.current().await.is_none());
    }

    #[tokio::test]
    async fn a_failed_refresh_keeps_the_previous_manifest() {
        let dir = tempfile_dir::TempDir::new();
        let path = write_manifest(&dir, BASIC);
        let store = ManifestStore::new(ManifestSource::File(path.clone()));
        store.refresh().await;
        let good = store.current().await.unwrap();

        std::fs::write(&path, "not json").unwrap();
        store.refresh().await;
        let still = store.current().await.unwrap();
        assert!(Arc::ptr_eq(&good, &still));
    }

    #[tokio::test]
    async fn a_schema_too_new_is_ignored() {
        let dir = tempfile_dir::TempDir::new();
        let path = write_manifest(
            &dir,
            r#"{"schema": 2, "generated": "x", "vector": {}, "basemaps": {}}"#,
        );
        let store = ManifestStore::new(ManifestSource::File(path));
        store.refresh().await;
        assert!(store.current().await.is_none());
    }

    #[tokio::test]
    async fn a_changed_file_is_picked_up() {
        let dir = tempfile_dir::TempDir::new();
        let path = write_manifest(&dir, BASIC);
        let store = ManifestStore::new(ManifestSource::File(path.clone()));
        store.refresh().await;
        let v1 = store.current().await.unwrap().vector["cat/coll"].v.clone();
        assert_eq!(v1, "abc123");

        // Ensure a different mtime even on coarse filesystem clocks.
        std::thread::sleep(std::time::Duration::from_millis(20));
        std::fs::write(&path, BASIC.replace("abc123", "def456")).unwrap();
        store.refresh().await;
        let v2 = store.current().await.unwrap().vector["cat/coll"].v.clone();
        assert_eq!(v2, "def456");
    }

    #[test]
    fn unknown_top_level_and_entry_keys_are_ignored() {
        let json = r#"{
            "schema": 1,
            "generated": "x",
            "vector": {"k": {"u": "https://e/a.pmtiles", "v": "v1", "t": "mvt", "z": [0, 1], "extra": true}},
            "basemaps": {},
            "unknown_top_level": 42
        }"#;
        let manifest = parse_manifest(json.as_bytes()).unwrap();
        assert_eq!(manifest.vector["k"].v, "v1");
    }
}
