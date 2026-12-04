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
pub mod headercache;
pub mod manifest;
pub mod refresh;
pub mod respond;
pub mod route;
pub mod timing;

use std::collections::HashSet;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use http::{Method, Request, Response, StatusCode};
use pmtiles::{AsyncPmTilesReader, HttpBackend, PmtError, TileCoord};

use archive::{
    DecompressError, LimitedBackend, MAX_DECOMPRESSED_TILE_BYTES, MAX_UPSTREAM_READ_BYTES,
};
use dircache::{DirCaches, SharedDirCache};
use headercache::{CachedHeader, HeaderCaches, HeaderCachingBackend};
use manifest::{Entry, ManifestSource, ManifestStore};
use respond::{
    CachePolicy, apply_common_headers, error_response, if_none_match_matches, tile_etag,
};
use route::{Namespace, TileKind, TileRequest};
use timing::{SLOW_REQUEST_MS, Timings};

/// Per-request upstream work above this is refused (contracts §4): two
/// sequential reads (header+root, then tile data) must fit inside the
/// Lambda function's own ~9 s timeout.
const TOTAL_UPSTREAM_TIMEOUT: Duration = Duration::from_secs(8);

/// Shared state for one gateway process: the manifest, the directory cache,
/// and the HTTP client used to read archives.
pub struct State {
    pub manifest: ManifestStore,
    dir_caches: DirCaches,
    /// A1 (issue #4): the initial-read (header + root directory) cache. See
    /// `headercache`'s module docs for the correctness rule it must uphold.
    header_caches: HeaderCaches,
    http_client: reqwest::Client,
    /// Whether a manifest entry's `u` may be `http://` rather than `https://`.
    /// Always `false` in production; `handle()` never reads this from request
    /// data, so there is no way to reach it from a request. Exists only so
    /// tests can point at a localhost fixture server.
    allow_insecure_archive_urls: bool,
    /// The region this process reports via `x-portolan-gateway-region`
    /// (contracts §4). `None` (`State::new`'s default) emits no such header
    /// at all. Set with [`State::with_gateway_region`].
    gateway_region: Option<String>,
}

impl State {
    pub fn new(
        source: ManifestSource,
        directory_cache_mb: u64,
        header_cache_entries: u64,
        http_client: reqwest::Client,
    ) -> Self {
        Self {
            manifest: ManifestStore::new(source),
            dir_caches: DirCaches::new(directory_cache_mb * 1024 * 1024),
            header_caches: HeaderCaches::new(header_cache_entries),
            http_client,
            allow_insecure_archive_urls: false,
            gateway_region: None,
        }
    }

    /// The region this process reports via `x-portolan-gateway-region`
    /// (contracts §4); `None` emits no such header at all — `State::new`'s
    /// default.
    #[must_use]
    pub fn with_gateway_region(mut self, region: Option<String>) -> Self {
        self.gateway_region = region;
        self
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

    /// Discard directory-cache and header-cache handles for archive versions
    /// no longer present in the current manifest. Call this after each
    /// manifest refresh.
    pub async fn prune_caches(&self) {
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
        self.header_caches.retain(&live);
    }

    /// Test-only: whether `(u, v)`'s initial read is currently cached.
    #[doc(hidden)]
    pub fn header_cache_has_entry_for_test(&self, u: &str, v: &str) -> bool {
        self.header_caches.get(u, v).is_some()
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

/// Whether `s` is safe to use as an AWS region name: never empty, at most 32
/// bytes (real region names are far shorter; this is just a sanity cap), and
/// `[a-z0-9-]` only — the same set every real AWS region name uses, and
/// narrow enough that the value is always a valid HTTP header value too.
fn is_valid_region(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 32
        && s.bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// The region this gateway process runs in, for `x-portolan-gateway-region`
/// (contracts §4): `PORTOLAN_GATEWAY_REGION`, falling back to `AWS_REGION`;
/// trimmed; `None` if neither is set, or the trimmed value doesn't look like
/// a region name ([`is_valid_region`]) — logged once, naming the variable,
/// never its value.
pub fn gateway_region_from_env() -> Option<String> {
    let (var, raw) = std::env::var("PORTOLAN_GATEWAY_REGION")
        .map(|v| ("PORTOLAN_GATEWAY_REGION", v))
        .or_else(|_| std::env::var("AWS_REGION").map(|v| ("AWS_REGION", v)))
        .ok()?;
    let trimmed = raw.trim();
    if is_valid_region(trimmed) {
        Some(trimmed.to_string())
    } else {
        tracing::warn!(
            event = "invalid_env_var",
            var,
            "value is not a valid AWS region name; reporting no gateway region"
        );
        None
    }
}

/// The AWS region `MANIFEST_BUCKET` lives in (contracts §3): the explicit
/// `manifest_region` (`MANIFEST_REGION`) if it is set and non-blank once
/// trimmed, otherwise `aws_region` (`AWS_REGION`) under the same rule,
/// otherwise `None`.
pub fn manifest_region(manifest_region: Option<&str>, aws_region: Option<&str>) -> Option<String> {
    fn cleaned(s: Option<&str>) -> Option<String> {
        let s = s?.trim();
        (!s.is_empty()).then(|| s.to_string())
    }
    cleaned(manifest_region).or_else(|| cleaned(aws_region))
}

/// Build a [`ManifestSource`] from `MANIFEST_PATH` or `MANIFEST_BUCKET` +
/// `MANIFEST_KEY` (contracts §3). The S3 client's region is `MANIFEST_REGION`
/// (the region `MANIFEST_BUCKET` itself lives in), falling back to
/// `AWS_REGION` — see [`manifest_region`]. A gateway running outside the
/// bucket's region that does not set `MANIFEST_REGION` will have every
/// manifest read fail.
pub async fn manifest_source_from_env() -> Result<ManifestSource, String> {
    if let Ok(path) = std::env::var("MANIFEST_PATH") {
        return Ok(ManifestSource::File(path.into()));
    }
    let bucket = std::env::var("MANIFEST_BUCKET")
        .map_err(|_| "neither MANIFEST_PATH nor MANIFEST_BUCKET is set".to_string())?;
    let key = std::env::var("MANIFEST_KEY")
        .map_err(|_| "MANIFEST_BUCKET is set but MANIFEST_KEY is not".to_string())?;

    let manifest_region_env = std::env::var("MANIFEST_REGION").ok();
    let aws_region_env = std::env::var("AWS_REGION").ok();
    let region = manifest_region(manifest_region_env.as_deref(), aws_region_env.as_deref());

    let mut loader = aws_config::defaults(aws_config::BehaviorVersion::latest());
    if let Some(region) = region {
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
    let region = state.gateway_region.as_deref();

    if req.method() == Method::OPTIONS {
        return options_response(generated.as_deref(), region);
    }
    if req.method() != Method::GET && req.method() != Method::HEAD {
        return method_not_allowed(generated.as_deref(), region);
    }
    let head_only = req.method() == Method::HEAD;

    let Some(tile_req) = route::parse(req.uri().path()) else {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "not found",
            generated.as_deref(),
            region,
        );
    };

    let Some(manifest) = manifest else {
        // No manifest has ever loaded: we cannot tell whether any key exists.
        return error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "no-store",
            "manifest unavailable",
            None,
            region,
        );
    };

    // Issue #18: the versioned vector route (contracts §2). `version_candidate`
    // is only ever a candidate (route::parse has no manifest access, so it
    // cannot confirm it) -- here, with the manifest in hand, we confirm it by
    // looking up the CANDIDATE id (the key with the version-shaped segment
    // stripped) and committing to the versioned interpretation only if that
    // id is actually a live tileset. If it is not, we fall back to the full,
    // unversioned key exactly as `route::parse` always made available, so a
    // live tileset whose own final id segment happens to be 12 lowercase hex
    // characters is never misrouted (contracts §2's disambiguation rule).
    let mut requested_version: Option<&str> = None;
    let (entry, mut policy) = match tile_req.namespace {
        Namespace::Vector => {
            if let Some((candidate_key, v)) = tile_req.version_candidate
                && let Some(e) = manifest.vector.get(candidate_key)
            {
                requested_version = Some(v);
                // Tentatively immutable; downgraded to mutable below if `v`
                // turns out not to match the tileset's current token.
                (Some(e), CachePolicy::Immutable)
            } else {
                (manifest.vector.get(tile_req.key), CachePolicy::Mutable)
            }
        }
        Namespace::Basemaps => (manifest.basemaps.get(tile_req.key), CachePolicy::Immutable),
    };
    let Some(entry) = entry else {
        // `requested_version` is only ever set in the branch above that
        // already found an `entry` for the candidate id, so reaching here
        // with it set would be a contradiction -- this is always the plain
        // unknown-tileset case (contracts §2's disambiguation rule already
        // fell back to the unversioned key before we got here).
        debug_assert!(requested_version.is_none());
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "unknown tileset",
            generated.as_deref(),
            region,
        );
    };

    // The path named a tileset that exists, but under the versioned route
    // with a mismatched (or by construction, since the manifest has no
    // history of past tokens, simply unknown) `v`. Design ruling (PR #19
    // review, findings 1/3/4): this must never 404 -- a pasted URL would
    // then break permanently once the tileset resyncs to a new `v`, and
    // there are unavoidable timing windows (e.g. between a resync and a
    // CDN invalidation landing) where a perfectly current client request
    // still carries a token that is technically stale. So a mismatch is
    // served exactly like the unversioned route: the tileset's CURRENT
    // tile, under the same mutable policy (contracts §2). Only an exact `v`
    // match keeps the immutable policy set above.
    if let Some(v) = requested_version
        && v != entry.v
    {
        policy = CachePolicy::Mutable;
    }

    let Some(kind) = route::TileKind::from_manifest_t(&entry.t) else {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "archive tile type is not one this gateway serves",
            generated.as_deref(),
            region,
        );
    };
    if kind != tile_req.ext {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "extension does not match the archive's tile type",
            generated.as_deref(),
            region,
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
    // A2 (issue #4): the handler-time entry of `Server-Timing`, and the
    // threshold for the one slow-request `tracing` line (brief A2.3).
    let total_start = Instant::now();
    let region = state.gateway_region.as_deref();

    // `route::parse` already enforced contracts §2's `0 <= z <= 30` and
    // `0 <= x, y < 2^z`, which is strictly inside what `TileCoord` itself
    // accepts (it allows z up to 31), so this cannot fail.
    let Ok(coord) = TileCoord::new(tile_req.z, tile_req.x, tile_req.y) else {
        return error_response(
            StatusCode::NOT_FOUND,
            respond::NOT_FOUND_CACHE_CONTROL,
            "invalid coordinate",
            generated,
            region,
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
            region,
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

    // A timed-out attempt never finishes building a `Timings`: its future
    // was dropped mid-flight, so there is nothing trustworthy to report
    // (brief A2.1: "tile responses ... where timings exist").
    let Ok((timings, result)) = outcome else {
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
            region,
        );
    };

    let tile = match result {
        Ok(TileOutcome::Absent) => None,
        Ok(TileOutcome::Tile(bytes)) => Some(bytes),
        Err(ArchiveFailure::VersionDrift) => {
            tracing::error!(
                event = "archive_read_failed",
                archive = %entry.u,
                version = %entry.v,
                "archive header no longer matches the manifest"
            );
            state.dir_caches.drop_entry(&entry.u, &entry.v);
            state.header_caches.drop_entry(&entry.u, &entry.v);
            let mut resp = error_response(
                StatusCode::SERVICE_UNAVAILABLE,
                "no-store",
                "archive changed underneath the manifest",
                generated,
                region,
            );
            apply_timing(&mut resp, &timings, total_start, tile_req.key);
            return resp;
        }
        Err(ArchiveFailure::TooLarge) => {
            tracing::error!(
                event = "archive_read_failed",
                archive = %entry.u,
                version = %entry.v,
                "tile exceeds the decompressed size limit"
            );
            let mut resp = error_response(
                StatusCode::BAD_GATEWAY,
                "no-store",
                "tile exceeds the size limit",
                generated,
                region,
            );
            apply_timing(&mut resp, &timings, total_start, tile_req.key);
            return resp;
        }
        Err(ArchiveFailure::Upstream(err)) => {
            let mut resp = map_pmt_error(state, entry, err, generated);
            apply_timing(&mut resp, &timings, total_start, tile_req.key);
            return resp;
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
        apply_common_headers(&mut resp, generated, region);
        apply_timing(&mut resp, &timings, total_start, tile_req.key);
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
    apply_common_headers(&mut resp, generated, region);
    apply_timing(&mut resp, &timings, total_start, tile_req.key);
    resp
}

/// A2 (issue #4): set `Server-Timing` (contracts §4 amendment) and, only for
/// a slow request, one structured `tracing` line naming the tileset ID —
/// which never goes in the header itself (brief A2.1: fixed tokens and
/// numbers only).
fn apply_timing(
    resp: &mut Response<Vec<u8>>,
    timings: &Timings,
    total_start: Instant,
    tileset: &str,
) {
    let total = total_start.elapsed();
    let value = timings.header_value(total);
    if let Ok(v) = http::HeaderValue::from_str(&value) {
        resp.headers_mut().insert("server-timing", v);
    }
    if total.as_millis() as u64 >= SLOW_REQUEST_MS {
        tracing::warn!(
            event = "slow_request",
            tileset,
            hdr_ms = timings.hdr_dur.as_secs_f64() * 1000.0,
            hdr_hit = timings.hdr_hit,
            leaf_ms = timings.leaf_dur.as_secs_f64() * 1000.0,
            leaf_count = timings.leaf_count,
            tile_ms = timings.tile_dur.map(|d| d.as_secs_f64() * 1000.0),
            dec_ms = timings.dec_dur.map(|d| d.as_secs_f64() * 1000.0),
            total_ms = total.as_secs_f64() * 1000.0,
            "request exceeded the slow-request threshold"
        );
    }
}

/// One attempt at [`read_tile`]'s whole job (open, check, fetch, decompress),
/// plus what `read_tile` needs to judge whether a cache-served attempt was
/// actually validated (fix round 1's invariant).
struct Attempt {
    timings: Timings,
    result: Result<TileOutcome, ArchiveFailure>,
    /// Whether any read other than the initial one happened at all (R3: a
    /// cache hit with none at all — e.g. an absent tile resolved entirely
    /// from the cached root directory — validates nothing).
    had_later_read: bool,
    /// Whether any later read came back with no validator at all (R1): the
    /// crate's own change-detection silently skips the comparison when
    /// either side is absent, so this never surfaces as an error on its
    /// own.
    any_read_without_validator: bool,
}

/// Read and serve one tile from the archive `entry` names (contracts §4),
/// bounded throughout: any single upstream read above
/// [`MAX_UPSTREAM_READ_BYTES`] is refused before it is made, and a
/// decompressed tile above [`MAX_DECOMPRESSED_TILE_BYTES`] is refused as
/// soon as decompression would cross that line.
///
/// A1 (issue #4) + fix rounds 1-2: `attempt_read` first tries
/// `state.header_caches` for this archive version's initial (header + root
/// directory) read. A cache-served attempt is accepted only if it completed
/// WITHOUT ERROR (tile found or confirmed absent) AND was validated: a
/// *later* upstream read in the same attempt carried a validator and the
/// crate found it equal to the stored one (`Attempt::had_later_read` and
/// `!any_read_without_validator`) — see `headercache`'s module docs for why.
/// Otherwise the cache-served attempt is discarded — ANY error at all
/// (`SourceModified`, an upstream status, a read-limit, decompression, a
/// tile-type mismatch, whatever kind) disqualifies it just as much as an
/// unvalidated success does — and this function makes exactly ONE retry
/// with the header cache bypassed; only the retry's outcome is ever
/// returned.
///
/// Fix round 2 G2: an error on the cache-served attempt also means its
/// leaf-directory cache handle is suspect (the discarded attempt, or an
/// earlier request under the same now-dropped state, may have populated it
/// from content that has since moved) — the retry must fetch a *fresh*
/// handle after dropping, never reuse the one taken before this request's
/// first attempt. R1/R3 (no error, just unvalidated) do NOT drop either
/// cache or fetch a fresh handle: nothing here says the archive actually
/// changed, and R3 in particular (zero upstream reads at all) is re-
/// validated for real once the retry's own fresh initial read checks its
/// header hash against `v`, exactly as the pre-cache gateway did on every
/// request.
///
/// Both attempts run inside the same `tokio::time::timeout` the caller
/// (`serve_tile`) already wraps this whole call in, so a retry never gets
/// an extended time budget — if there isn't enough left, the caller's
/// existing timeout branch answers as it does today.
async fn read_tile(
    state: &State,
    entry: &Entry,
    cache: SharedDirCache,
    coord: TileCoord,
    requested_kind: TileKind,
) -> (Timings, Result<TileOutcome, ArchiveFailure>) {
    let cached = state.header_caches.get(&entry.u, &entry.v);
    let hdr_hit = cached.is_some();
    let attempt = attempt_read(state, entry, cache.clone(), coord, requested_kind, cached).await;

    if !hdr_hit {
        // No cache was involved: today's pre-existing behaviour, unchanged.
        return (attempt.timings, attempt.result);
    }

    let validated =
        attempt.result.is_ok() && attempt.had_later_read && !attempt.any_read_without_validator;
    if validated {
        return (attempt.timings, attempt.result);
    }

    let retry_cache = if attempt.result.is_err() {
        // G1: any error on a cache-served attempt is untrusted. G2: drop
        // both caches' entries and get a FRESH leaf-directory handle for
        // the retry — never the one this request (or an earlier one)
        // already populated under the now-suspect state.
        state.dir_caches.drop_entry(&entry.u, &entry.v);
        state.header_caches.drop_entry(&entry.u, &entry.v);
        state.dir_caches.for_archive(&entry.u, &entry.v).0
    } else if attempt.any_read_without_validator {
        // R1: a later read succeeded but carried no validator at all, so
        // nothing confirmed the cached header is still good (fix round 3
        // H1). Drop only the header-cache entry: an inconsistent host must
        // not be re-cached and re-discarded forever (`maybe_store` already
        // refuses to re-store this attempt's own result for the same
        // reason). The leaf-directory cache and its handle are untouched —
        // nothing here says the archive actually changed.
        state.header_caches.drop_entry(&entry.u, &entry.v);
        cache
    } else {
        // R3: zero later reads happened at all. Drop nothing; the retry's
        // own fresh initial read re-validates the header for real, and
        // will not store unless it too has at least one later read, all
        // carrying validators.
        cache
    };
    let retry = attempt_read(state, entry, retry_cache, coord, requested_kind, None).await;
    (retry.timings.with_retried(), retry.result)
}

/// One attempt at opening `entry`'s archive and reading `coord`'s tile,
/// decompressed — the body `read_tile` may run twice (once cache-served,
/// once as the fix-round-1 retry). `cached` is the initial-read cache's
/// entry to try, or `None` to bypass it entirely (every retry does).
async fn attempt_read(
    state: &State,
    entry: &Entry,
    cache: SharedDirCache,
    coord: TileCoord,
    requested_kind: TileKind,
    cached: Option<Arc<CachedHeader>>,
) -> Attempt {
    let hdr_hit = cached.is_some();
    let inner = match HttpBackend::try_from(state.http_client.clone(), entry.u.as_str()) {
        Ok(inner) => inner,
        Err(err) => {
            return Attempt {
                timings: Timings::default(),
                result: Err(ArchiveFailure::Upstream(err)),
                had_later_read: false,
                any_read_without_validator: false,
            };
        }
    };

    let captured: headercache::CapturedInitialRead = Arc::new(Mutex::new(None));
    let hdr_dur = Arc::new(Mutex::new(Duration::ZERO));
    let other_reads = Arc::new(Mutex::new(Vec::new()));
    let any_read_without_validator = Arc::new(Mutex::new(false));
    let timed = HeaderCachingBackend::new(
        inner,
        cached,
        captured.clone(),
        hdr_dur.clone(),
        other_reads.clone(),
        any_read_without_validator.clone(),
    );
    // `LimitedBackend`'s own size-limit check and header-byte capture
    // (for the header-hash check below) apply unchanged, whether the
    // offset-0 read came from the network or from `HeaderCachingBackend`'s
    // cache — see its module docs.
    let captured_header: Arc<Mutex<Option<bytes::Bytes>>> = Arc::new(Mutex::new(None));
    let backend = LimitedBackend::new(timed, MAX_UPSTREAM_READ_BYTES, captured_header.clone());

    let finish = |timings: Timings, result: Result<TileOutcome, ArchiveFailure>| {
        let other_reads = other_reads.lock().unwrap_or_else(|e| e.into_inner());
        Attempt {
            timings,
            result,
            had_later_read: !other_reads.is_empty(),
            any_read_without_validator: *any_read_without_validator
                .lock()
                .unwrap_or_else(|e| e.into_inner()),
        }
    };
    let read_timings = || {
        Timings::from_reads(
            *hdr_dur.lock().unwrap_or_else(|e| e.into_inner()),
            hdr_hit,
            other_reads
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .clone(),
            false,
        )
    };

    let reader = match AsyncPmTilesReader::try_from_source_and_cache(backend, cache).await {
        Ok(reader) => reader,
        Err(err) => return finish(read_timings(), Err(ArchiveFailure::Upstream(err))),
    };

    let header_bytes = captured_header
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    if let Some(header_bytes) = &header_bytes
        && let Some(actual_v) = archive::header_hash(header_bytes)
        && actual_v != entry.v
    {
        return finish(read_timings(), Err(ArchiveFailure::VersionDrift));
    }

    let header = reader.get_header();
    if header.tile_type != requested_kind.to_pmtiles_type() {
        return finish(read_timings(), Err(ArchiveFailure::VersionDrift));
    }
    let compression = header.tile_compression;

    // Fix round 3 H1: storing is decided once, below, after this attempt
    // is fully known — not here, right after the checks above — because an
    // attempt that completes without error but with a later read missing
    // a validator must NOT store (see `maybe_store`'s docs): storing it
    // anyway is exactly what made an inconsistent host's gateway reads
    // double forever (cache-served attempt -> R1 discard -> retry ->
    // retry re-stores -> next request repeats).
    let tile_result = reader.get_tile(coord).await;
    let other_reads_snapshot = other_reads
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    let hdr_dur_snapshot = *hdr_dur.lock().unwrap_or_else(|e| e.into_inner());
    let any_missing_snapshot = *any_read_without_validator
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    let had_later_read = !other_reads_snapshot.is_empty();
    let may_store = !hdr_hit && had_later_read && !any_missing_snapshot;

    let compressed = match tile_result {
        Ok(Some(compressed)) => compressed,
        Ok(None) => {
            maybe_store(state, entry, may_store, &captured);
            let timings =
                Timings::from_reads(hdr_dur_snapshot, hdr_hit, other_reads_snapshot, false);
            return Attempt {
                timings,
                result: Ok(TileOutcome::Absent),
                had_later_read,
                any_read_without_validator: any_missing_snapshot,
            };
        }
        Err(err) => {
            let timings =
                Timings::from_reads(hdr_dur_snapshot, hdr_hit, other_reads_snapshot, false);
            return Attempt {
                timings,
                result: Err(ArchiveFailure::Upstream(err)),
                had_later_read,
                any_read_without_validator: any_missing_snapshot,
            };
        }
    };

    let dec_start = Instant::now();
    let decompressed =
        archive::decompress_bounded(compression, &compressed, MAX_DECOMPRESSED_TILE_BYTES);
    let dec_dur = dec_start.elapsed();
    let timings = Timings::from_reads(hdr_dur_snapshot, hdr_hit, other_reads_snapshot, true)
        .with_dec_dur(dec_dur);

    let result = match decompressed {
        Ok(bytes) => {
            maybe_store(state, entry, may_store, &captured);
            Ok(TileOutcome::Tile(bytes))
        }
        Err(DecompressError::TooLarge) => Err(ArchiveFailure::TooLarge),
        Err(DecompressError::Failed) => Err(ArchiveFailure::Upstream(
            PmtError::UnsupportedCompression(compression),
        )),
    };
    Attempt {
        timings,
        result,
        had_later_read,
        any_read_without_validator: any_missing_snapshot,
    }
}

/// Store this attempt's captured initial read, if `may_store` says it
/// qualifies (fix round 3 H1): a genuine miss this attempt (a hit has
/// nothing new to store), AND it completed without error with at least one
/// later read, all of which carried a validator. An attempt with zero
/// later reads (an absent tile resolved entirely from the root directory)
/// does not store either way — nothing validated it, so storing it would
/// let a later request trust an entry nothing ever checked.
///
/// The validator on the initial read itself is checked here too (as
/// before): without one, `pmtiles` cannot compare later reads against it
/// at all, so caching it would silently defeat the check regardless of
/// what later reads do.
fn maybe_store(
    state: &State,
    entry: &Entry,
    may_store: bool,
    captured: &headercache::CapturedInitialRead,
) {
    if !may_store {
        return;
    }
    if let Some((bytes, Some(validator))) =
        captured.lock().unwrap_or_else(|e| e.into_inner()).take()
    {
        state.header_caches.store(
            &entry.u,
            &entry.v,
            CachedHeader {
                bytes,
                data_version_string: validator,
            },
        );
    }
}

/// Map a [`PmtError`] from opening/reading an archive onto the right
/// response, and drop the cached directory (and, for a detected archive
/// change, the A1 header cache too) on a detected mid-request modification
/// (contracts §4 / brief A1.4).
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
    let region = state.gateway_region.as_deref();
    match err {
        // The archive changed underneath a cached directory: drop both
        // caches' entries for it, so the next request starts over rather
        // than risk replaying a leaf directory, or an initial read, against
        // content that moved under it.
        PmtError::SourceModified => {
            state.dir_caches.drop_entry(&entry.u, &entry.v);
            state.header_caches.drop_entry(&entry.u, &entry.v);
            error_response(
                StatusCode::SERVICE_UNAVAILABLE,
                "no-store",
                "archive changed while being read",
                generated,
                region,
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
            region,
        ),
    }
}

/// `OPTIONS` preflight response (contracts §4).
fn options_response(generated: Option<&str>, gateway_region: Option<&str>) -> Response<Vec<u8>> {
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
    apply_common_headers(&mut resp, generated, gateway_region);
    resp
}

/// Any method other than `GET`, `HEAD`, `OPTIONS` (contracts §4).
fn method_not_allowed(generated: Option<&str>, gateway_region: Option<&str>) -> Response<Vec<u8>> {
    error_response(
        StatusCode::METHOD_NOT_ALLOWED,
        "public, max-age=300",
        "method not allowed",
        generated,
        gateway_region,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manifest_region_prefers_the_explicit_variable() {
        assert_eq!(
            manifest_region(Some("us-west-2"), Some("eu-central-1")).as_deref(),
            Some("us-west-2")
        );
        assert_eq!(
            manifest_region(None, Some("eu-central-1")).as_deref(),
            Some("eu-central-1")
        );
        assert_eq!(
            manifest_region(Some("  "), Some("eu-central-1")).as_deref(),
            Some("eu-central-1"),
            "a blank explicit value must fall back, not win as 'set but empty'"
        );
        assert_eq!(manifest_region(None, None), None);
    }

    /// The pure validator `gateway_region_from_env` delegates to, so this
    /// test needs no env mutation (and so can't race other tests' env vars).
    #[test]
    fn gateway_region_validator_rejects_unsafe_values() {
        assert!(is_valid_region("eu-central-1"));
        assert!(is_valid_region("us-west-2"));
        assert!(is_valid_region(&"a".repeat(32)), "32 bytes is still fine");
        assert!(!is_valid_region(""), "empty is rejected");
        assert!(!is_valid_region("EU-Central-1"), "uppercase is rejected");
        assert!(!is_valid_region("eu_central_1"), "underscore is rejected");
        assert!(
            !is_valid_region(&"a".repeat(33)),
            "over the length cap is rejected"
        );
    }
}
