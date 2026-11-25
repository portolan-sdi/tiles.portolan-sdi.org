//! `pmtiles-gateway`: serves z/x/y tiles out of remote PMTiles archives.
//!
//! All behaviour lives in [`handle`], over plain [`http`] types, so the same
//! logic runs behind `src/bin/lambda.rs` (a Lambda Function URL) and
//! `src/bin/local.rs` (a development server). See `docs/contracts.md` §2–4 in
//! the repository root for the routes, manifest shape, and HTTP behaviour this
//! implements.
//!
//! Some of the URL-parsing and response-header ideas here are ported from
//! <https://github.com/source-cooperative/data.source.coop> pull request #228
//! (by this project's owner; Apache-2.0) — see the module docs on [`route`]
//! and [`respond`] for exactly what, and why the rest does not apply.

pub mod archive;
pub mod dircache;
pub mod manifest;
pub mod refresh;
pub mod respond;
pub mod route;

use std::collections::HashSet;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use http::{Method, Request, Response, StatusCode};
use pmtiles::{AsyncPmTilesReader, HttpBackend, PmtError, TileCoord};

use archive::{
    DecompressError, LimitedBackend, MAX_DECOMPRESSED_TILE_BYTES, MAX_UPSTREAM_READ_BYTES,
};
use dircache::{DirCaches, SharedDirCache};
use manifest::{Entry, ManifestSource, ManifestStore};
use respond::{
    CachePolicy, apply_common_headers, error_response, if_none_match_matches, tile_etag,
};
use route::{Namespace, TileKind, TileRequest};

/// Per-request upstream work above this is refused (contracts §4): two
/// sequential reads (header+root, then tile data) must fit inside the
/// Lambda function's own ~9 s timeout.
const TOTAL_UPSTREAM_TIMEOUT: Duration = Duration::from_secs(8);

/// Shared state for one gateway process: the manifest, the directory cache,
/// and the HTTP client used to read archives.
pub struct State {
    pub manifest: ManifestStore,
    dir_caches: DirCaches,
    http_client: reqwest::Client,
    /// Whether a manifest entry's `u` may be `http://` rather than `https://`.
    /// Always `false` in production; `handle()` never reads this from request
    /// data, so there is no way to reach it from a request. Exists only so
    /// tests can point at a localhost fixture server.
    allow_insecure_archive_urls: bool,
}

impl State {
    pub fn new(
        source: ManifestSource,
        directory_cache_mb: u64,
        http_client: reqwest::Client,
    ) -> Self {
        Self {
            manifest: ManifestStore::new(source),
            dir_caches: DirCaches::new(directory_cache_mb * 1024 * 1024),
            http_client,
            allow_insecure_archive_urls: false,
        }
    }

    /// Test-only: allow a manifest entry's `u` to be `http://`, for a
    /// localhost fixture server. Nothing in request handling calls this, and
    /// no request data reaches it — it can only be turned on by code that
    /// constructs a `State` directly, which production code never does with
    /// anything but `false`.
    #[doc(hidden)]
    #[must_use]
    pub fn allow_insecure_archive_urls_for_tests(mut self) -> Self {
        self.allow_insecure_archive_urls = true;
        self
    }

    /// Test-only: the directory-cache handle currently stored for `(u, v)`,
    /// so a test can prove a handle was (or was not) dropped/replaced via
    /// `Arc::ptr_eq` on `SharedDirCache::inner()`, rather than trusting the
    /// response status alone.
    #[doc(hidden)]
    pub fn dir_cache_handle_for_test(&self, u: &str, v: &str) -> dircache::SharedDirCache {
        self.dir_caches.for_archive(u, v).0
    }

    /// Discard directory-cache handles for archive versions no longer present
    /// in the current manifest. Call this after each manifest refresh.
    pub async fn prune_dir_caches(&self) {
        let Some(manifest) = self.manifest.current().await else {
            return;
        };
        let live: HashSet<(String, String)> = manifest
            .vector
            .values()
            .chain(manifest.basemaps.values())
            .map(|e| (e.u.clone(), e.v.clone()))
            .collect();
        self.dir_caches.retain(&live);
    }
}

/// A `reqwest::Client` with the connect/per-read timeouts contracts call for
/// (connect 3 s, 4 s per read — the overall 8 s-per-request budget is
/// enforced separately, around all of one request's upstream work, since a
/// cold request needs two sequential reads).
pub fn build_http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(3))
        .timeout(Duration::from_secs(4))
        .build()
        .expect("static client configuration is always valid")
}

/// `DIRECTORY_CACHE_MB`, default 64.
pub fn directory_cache_mb_from_env() -> u64 {
    std::env::var("DIRECTORY_CACHE_MB")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(64)
}

/// Build a [`ManifestSource`] from `MANIFEST_PATH` or `MANIFEST_BUCKET` +
/// `MANIFEST_KEY` (contracts §3).
pub async fn manifest_source_from_env() -> Result<ManifestSource, String> {
    if let Ok(path) = std::env::var("MANIFEST_PATH") {
        return Ok(ManifestSource::File(path.into()));
    }
    let bucket = std::env::var("MANIFEST_BUCKET")
        .map_err(|_| "neither MANIFEST_PATH nor MANIFEST_BUCKET is set".to_string())?;
    let key = std::env::var("MANIFEST_KEY")
        .map_err(|_| "MANIFEST_BUCKET is set but MANIFEST_KEY is not".to_string())?;

    let mut loader = aws_config::defaults(aws_config::BehaviorVersion::latest());
    if let Ok(region) = std::env::var("AWS_REGION") {
        loader = loader.region(aws_config::Region::new(region));
    }
    let sdk_config = loader.load().await;
    let client = aws_sdk_s3::Client::new(&sdk_config);
    Ok(ManifestSource::S3 {
        client,
        bucket,
        key,
    })
}

/// Handle one request. Contains all of this gateway's behaviour
/// (contracts §4); the body type is never read, so any `B` — `lambda_http`'s
/// request body, a local server's, or `()` — works.
pub async fn handle<B>(req: Request<B>, state: &State) -> Response<Vec<u8>> {
    let manifest = state.manifest.current().await;
    // Owned, rather than borrowed from `manifest`, so that `manifest` can
    // later be narrowed from `Option<Arc<Manifest>>` to `Arc<Manifest>`
    // without fighting the borrow checker over a `&str` into its old home.
    let generated: Option<String> = manifest.as_ref().map(|m| m.generated.clone());

    if req.method() == Method::OPTIONS {
        return options_response(generated.as_deref());
    }
    if req.method() != Method::GET && req.method() != Method::HEAD {
        return method_not_allowed(generated.as_deref());
    }
    let head_only = req.method() == Method::HEAD;

    let Some(tile_req) = route::parse(req.uri().path()) else {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "not found",
            generated.as_deref(),
        );
    };

    let Some(manifest) = manifest else {
        // No manifest has ever loaded: we cannot tell whether any key exists.
        return error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "no-store",
            "manifest unavailable",
            None,
        );
    };

    let (entry, policy) = match tile_req.namespace {
        Namespace::Vector => (manifest.vector.get(tile_req.key), CachePolicy::Mutable),
        Namespace::Basemaps => (manifest.basemaps.get(tile_req.key), CachePolicy::Immutable),
    };
    let Some(entry) = entry else {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "unknown tileset",
            generated.as_deref(),
        );
    };

    let Some(kind) = route::TileKind::from_manifest_t(&entry.t) else {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "archive tile type is not one this gateway serves",
            generated.as_deref(),
        );
    };
    if kind != tile_req.ext {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "extension does not match the archive's tile type",
            generated.as_deref(),
        );
    };

    serve_tile(
        state,
        entry,
        &tile_req,
        policy,
        head_only,
        &req,
        generated.as_deref(),
    )
    .await
}

/// What reading one tile, once the archive is open, came back with.
enum TileOutcome {
    Tile(Vec<u8>),
    Absent,
}

/// Why reading a tile failed, once the archive is open.
enum ArchiveFailure {
    /// A `pmtiles`/backend-level failure: an unreachable origin, a malformed
    /// archive, an upstream read over the size limit, or (distinctly)
    /// [`PmtError::SourceModified`].
    Upstream(PmtError),
    /// The archive's own header no longer matches the manifest: its content
    /// hash doesn't equal the manifest's `v`, or its tile type doesn't equal
    /// the manifest's `t` (contracts §4: "archive changed underneath").
    VersionDrift,
    /// A decompressed tile would exceed [`MAX_DECOMPRESSED_TILE_BYTES`].
    TooLarge,
}

/// Read and serve one tile from the archive `entry` names, once the route has
/// resolved to a manifest entry whose declared type matches the URL's
/// extension.
async fn serve_tile<B>(
    state: &State,
    entry: &Entry,
    tile_req: &TileRequest<'_>,
    policy: CachePolicy,
    head_only: bool,
    req: &Request<B>,
    generated: Option<&str>,
) -> Response<Vec<u8>> {
    // `route::parse` already enforced contracts §2's `0 <= z <= 30` and
    // `0 <= x, y < 2^z`, which is strictly inside what `TileCoord` itself
    // accepts (it allows z up to 31), so this cannot fail.
    let Ok(coord) = TileCoord::new(tile_req.z, tile_req.x, tile_req.y) else {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "invalid coordinate",
            generated,
        );
    };

    if !entry.u.starts_with("https://") && !state.allow_insecure_archive_urls {
        tracing::error!(
            event = "archive_read_failed",
            archive = %entry.u,
            "manifest archive url is not https"
        );
        return error_response(
            StatusCode::BAD_GATEWAY,
            "no-store",
            "archive unreadable",
            generated,
        );
    }

    let (cache, cache_miss) = state.dir_caches.for_archive(&entry.u, &entry.v);
    if cache_miss {
        // The one "cache miss that reaches an origin" line contracts/brief
        // call for: the first time this process has needed this exact
        // archive version's directory. Nothing is logged for a request that
        // reuses an already-warm handle.
        tracing::info!(
            event = "directory_cache_miss",
            archive = %entry.u,
            version = %entry.v,
            "first read of this archive version in this process"
        );
    }

    let outcome = tokio::time::timeout(
        TOTAL_UPSTREAM_TIMEOUT,
        read_tile(state, entry, cache, coord, tile_req.ext),
    )
    .await;

    let tile = match outcome {
        Err(_elapsed) => {
            tracing::error!(
                event = "archive_read_failed",
                archive = %entry.u,
                version = %entry.v,
                "upstream work exceeded the 8s per-request budget"
            );
            return error_response(
                StatusCode::BAD_GATEWAY,
                "no-store",
                "archive unreadable",
                generated,
            );
        }
        Ok(Ok(TileOutcome::Absent)) => None,
        Ok(Ok(TileOutcome::Tile(bytes))) => Some(bytes),
        Ok(Err(ArchiveFailure::VersionDrift)) => {
            tracing::error!(
                event = "archive_read_failed",
                archive = %entry.u,
                version = %entry.v,
                "archive header no longer matches the manifest"
            );
            state.dir_caches.drop_entry(&entry.u, &entry.v);
            return error_response(
                StatusCode::SERVICE_UNAVAILABLE,
                "no-store",
                "archive changed underneath the manifest",
                generated,
            );
        }
        Ok(Err(ArchiveFailure::TooLarge)) => {
            tracing::error!(
                event = "archive_read_failed",
                archive = %entry.u,
                version = %entry.v,
                "tile exceeds the decompressed size limit"
            );
            return error_response(
                StatusCode::BAD_GATEWAY,
                "no-store",
                "tile exceeds the size limit",
                generated,
            );
        }
        Ok(Err(ArchiveFailure::Upstream(err))) => {
            return map_pmt_error(state, entry, err, generated);
        }
    };

    let Some(bytes) = tile else {
        // Absent is an ordinary, successful outcome for a sparse archive
        // (contracts §4: 204) — nothing is logged for it.
        let mut resp = Response::builder()
            .status(StatusCode::NO_CONTENT)
            .header(http::header::CACHE_CONTROL, policy.header_value())
            .body(Vec::new())
            .expect("a static header set is always valid");
        apply_common_headers(&mut resp, generated);
        return resp;
    };

    let etag = tile_etag(&bytes);
    let not_modified = req
        .headers()
        .get(http::header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|inm| if_none_match_matches(inm, &etag));

    let mut builder = Response::builder()
        .header(http::header::CACHE_CONTROL, policy.header_value())
        .header(http::header::ETAG, &etag);

    let body = if not_modified {
        builder = builder.status(StatusCode::NOT_MODIFIED);
        Vec::new()
    } else {
        builder = builder
            .status(StatusCode::OK)
            .header(http::header::CONTENT_TYPE, tile_req.ext.content_type())
            .header(http::header::CONTENT_LENGTH, bytes.len());
        if head_only { Vec::new() } else { bytes }
    };

    let mut resp = builder
        .body(body)
        .expect("a static header set is always valid");
    apply_common_headers(&mut resp, generated);
    resp
}

/// Open `entry`'s archive, verify it still matches the manifest, and read
/// one tile — decompressed, and bounded throughout (contracts §4): any
/// single upstream read above [`MAX_UPSTREAM_READ_BYTES`] is refused before
/// it is made, and a decompressed tile above [`MAX_DECOMPRESSED_TILE_BYTES`]
/// is refused as soon as decompression would cross that line.
async fn read_tile(
    state: &State,
    entry: &Entry,
    cache: SharedDirCache,
    coord: TileCoord,
    requested_kind: TileKind,
) -> Result<TileOutcome, ArchiveFailure> {
    let inner = HttpBackend::try_from(state.http_client.clone(), entry.u.as_str())
        .map_err(ArchiveFailure::Upstream)?;
    let captured_header: Arc<Mutex<Option<bytes::Bytes>>> = Arc::new(Mutex::new(None));
    let backend = LimitedBackend::new(inner, MAX_UPSTREAM_READ_BYTES, captured_header.clone());

    let reader = AsyncPmTilesReader::try_from_source_and_cache(backend, cache)
        .await
        .map_err(ArchiveFailure::Upstream)?;

    let header_bytes = captured_header
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    if let Some(header_bytes) = header_bytes
        && let Some(actual_v) = archive::header_hash(&header_bytes)
        && actual_v != entry.v
    {
        return Err(ArchiveFailure::VersionDrift);
    }

    let header = reader.get_header();
    if header.tile_type != requested_kind.to_pmtiles_type() {
        return Err(ArchiveFailure::VersionDrift);
    }
    let compression = header.tile_compression;

    let Some(compressed) = reader
        .get_tile(coord)
        .await
        .map_err(ArchiveFailure::Upstream)?
    else {
        return Ok(TileOutcome::Absent);
    };

    match archive::decompress_bounded(compression, &compressed, MAX_DECOMPRESSED_TILE_BYTES) {
        Ok(bytes) => Ok(TileOutcome::Tile(bytes)),
        Err(DecompressError::TooLarge) => Err(ArchiveFailure::TooLarge),
        Err(DecompressError::Failed) => Err(ArchiveFailure::Upstream(
            PmtError::UnsupportedCompression(compression),
        )),
    }
}

/// Map a [`PmtError`] from opening/reading an archive onto the right
/// response, and drop the cached directory on a detected mid-request
/// modification (contracts §4).
fn map_pmt_error(
    state: &State,
    entry: &Entry,
    err: PmtError,
    generated: Option<&str>,
) -> Response<Vec<u8>> {
    tracing::error!(
        event = "archive_read_failed",
        archive = %entry.u,
        version = %entry.v,
        error = %err,
        "failed to read archive"
    );
    match err {
        // The archive changed underneath a cached directory: drop it, so the
        // next request for this version starts over rather than risk
        // replaying a leaf directory against content that moved under it.
        PmtError::SourceModified => {
            state.dir_caches.drop_entry(&entry.u, &entry.v);
            error_response(
                StatusCode::SERVICE_UNAVAILABLE,
                "no-store",
                "archive changed while being read",
                generated,
            )
        }
        // Everything else is "archive unreadable / upstream error"
        // (contracts §4): an unreachable origin, a malformed archive, a read
        // over the upstream size limit, or a tile compression this build
        // cannot decompress.
        _ => error_response(
            StatusCode::BAD_GATEWAY,
            "no-store",
            "archive unreadable",
            generated,
        ),
    }
}

/// `OPTIONS` preflight response (contracts §4).
fn options_response(generated: Option<&str>) -> Response<Vec<u8>> {
    let mut resp = Response::builder()
        .status(StatusCode::NO_CONTENT)
        .header("access-control-allow-methods", "GET, HEAD, OPTIONS")
        .header(
            "access-control-allow-headers",
            "Range, If-None-Match, If-Modified-Since",
        )
        .header("access-control-max-age", "86400")
        .body(Vec::new())
        .expect("a static header set is always valid");
    apply_common_headers(&mut resp, generated);
    resp
}

/// Any method other than `GET`, `HEAD`, `OPTIONS` (contracts §4).
fn method_not_allowed(generated: Option<&str>) -> Response<Vec<u8>> {
    error_response(
        StatusCode::METHOD_NOT_ALLOWED,
        "public, max-age=300",
        "method not allowed",
        generated,
    )
}
