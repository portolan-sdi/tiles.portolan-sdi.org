//! Shared test support: PMTiles fixtures built in-process, a localhost
//! range-capable HTTP server to serve them from, and small manifest/state
//! helpers. Nothing here touches the network beyond localhost.
//!
//! Each `tests/*.rs` file compiles this module as its own copy, and no
//! single one uses every item here — `dead_code` is expected per copy, not a
//! sign of an actually-unused helper.
#![allow(dead_code)]

use std::io::Cursor;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pmtiles::{PmTilesWriter, TileCoord, TileType};

/// Deterministic, easy-to-recognize content for a tile at `(z, x, y)`. Chosen
/// so it never happens to start with `0x1f` (the gzip magic byte) — a
/// decompressed MVT tile read back as these exact bytes is proof the gateway
/// actually decompressed it rather than relaying the stored gzip bytes.
pub fn tile_bytes(z: u8, x: u32, y: u32) -> Vec<u8> {
    format!("tile-{z}-{x}-{y}").into_bytes()
}

/// A small gzip-compressed MVT archive, zooms 0-3, with a handful of tiles
/// and at least one missing coordinate within that range (z3/3/3).
pub fn build_mvt_archive() -> Vec<u8> {
    let mut buffer = Cursor::new(Vec::new());
    let mut writer = PmTilesWriter::new(TileType::Mvt)
        .min_zoom(0)
        .max_zoom(3)
        .create(&mut buffer)
        .expect("writer should create");
    for (z, x, y) in [
        (0u8, 0u32, 0u32),
        (1, 0, 0),
        (1, 1, 1),
        (2, 1, 1),
        (3, 2, 2),
        // (3, 3, 3) deliberately absent.
    ] {
        writer
            .add_tile(TileCoord::new(z, x, y).unwrap(), &tile_bytes(z, x, y))
            .expect("add_tile should succeed");
    }
    writer.finalize().expect("finalize should succeed");
    buffer.into_inner()
}

/// How many tiles [`build_mvt_archive_with_leaves`] adds — enough that
/// `pmtiles` splits its directory into a root plus at least one leaf
/// (fix round 2 G1/G2: those tests need a real leaf level, which every
/// other, much smaller fixture above never has — `pmtiles` keeps a small
/// enough directory entirely in the root). Verified empirically: at this
/// count, scattered across z15..=20 via [`leafy_tile_coord`], the root
/// directory alone exceeds the ~16 KiB root-directory budget `pmtiles`
/// enforces (`MAX_ROOT_DIR_BYTES` in its `writer/mod.rs`), so it falls back
/// to leaf pointers. `leaf_directory_length` asserts this directly from the
/// built bytes rather than trusting this comment to stay true.
pub const LEAFY_TILE_COUNT: usize = 9000;

/// A splitmix64 mix, used only to scatter [`leafy_tile_coord`]'s tile IDs
/// across a wide range. Sequential/adjacent tile IDs risk `pmtiles`'
/// run-length encoding collapsing many directory entries into very few,
/// which would defeat the point of this fixture.
fn splitmix64(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = x;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

/// The `(z, x, y)` coordinate [`build_mvt_archive_with_leaves`] assigns
/// tile index `i` (`0..LEAFY_TILE_COUNT`) to. A pure function of `i`, so a
/// test can name a tile's coordinate without rebuilding the archive to find
/// it.
pub fn leafy_tile_coord(i: usize) -> (u8, u32, u32) {
    let h = splitmix64(i as u64);
    let z = 15 + (h % 6) as u8; // 15..=20
    let bound = 1u64 << z;
    let x = ((h >> 8) % bound) as u32;
    let y = ((h >> 24) % bound) as u32;
    (z, x, y)
}

/// Deterministic, distinguishable content for tile index `i` in
/// [`build_mvt_archive_with_leaves`].
pub fn leafy_tile_bytes(i: usize) -> Vec<u8> {
    format!("leafy-tile-{i}").into_bytes()
}

/// A PMTiles v3 archive with a real leaf-directory level — see
/// [`LEAFY_TILE_COUNT`]'s docs for why the other fixtures in this module
/// never have one. `LEAFY_TILE_COUNT` tiles at [`leafy_tile_coord`]s,
/// each holding [`leafy_tile_bytes`].
pub fn build_mvt_archive_with_leaves() -> Vec<u8> {
    let mut buffer = Cursor::new(Vec::new());
    let mut writer = PmTilesWriter::new(TileType::Mvt)
        .min_zoom(0)
        .max_zoom(20)
        .create(&mut buffer)
        .expect("writer should create");
    for i in 0..LEAFY_TILE_COUNT {
        let (z, x, y) = leafy_tile_coord(i);
        writer
            .add_tile(TileCoord::new(z, x, y).unwrap(), &leafy_tile_bytes(i))
            .expect("add_tile should succeed");
    }
    writer.finalize().expect("finalize should succeed");
    buffer.into_inner()
}

/// The header's `leaf_length` field (bytes `48..56` of a PMTiles v3
/// archive — `pmtiles`'s own `Header` type does not expose it outside the
/// crate on a raw byte slice, only on an already-parsed reader). `> 0`
/// proves an archive really has a leaf-directory level, rather than
/// trusting [`LEAFY_TILE_COUNT`]'s comment to stay accurate.
pub fn leaf_directory_length(archive: &[u8]) -> u64 {
    u64::from_le_bytes(
        archive[48..56]
            .try_into()
            .expect("a PMTiles v3 header is at least 127 bytes"),
    )
}

/// A small raster (PNG-typed) archive, zoom 0-1, one tile.
pub fn build_png_archive() -> Vec<u8> {
    let mut buffer = Cursor::new(Vec::new());
    let mut writer = PmTilesWriter::new(TileType::Png)
        .min_zoom(0)
        .max_zoom(1)
        .create(&mut buffer)
        .expect("writer should create");
    writer
        .add_tile(TileCoord::new(0, 0, 0).unwrap(), &tile_bytes(0, 0, 0))
        .expect("add_tile should succeed");
    writer.finalize().expect("finalize should succeed");
    buffer.into_inner()
}

struct ServerState {
    bytes: Vec<u8>,
    /// `etag` to answer with for the `nth` request it serves, by index
    /// (0-based); the last entry answers every request past the end of the
    /// list. A single-element list means a constant ETag.
    etags: Vec<Option<String>>,
    /// When set, every request fails with a `500` instead of being served
    /// (fix round 2 case (e): proving a retry happens at most once even
    /// when the retry's own attempt also errors).
    fail: bool,
    /// When set, a request whose range starts at exactly this byte fails
    /// with a `416` instead of being served (fix round 3 H2).
    fail_start: Option<u64>,
}

/// A localhost HTTP server that answers range (`bytes=start-end`) `GET`
/// requests over an in-memory archive, the way pmtiles' `HttpBackend`
/// expects: it only ever sends bounded ranges, and only ever accepts a `206`.
pub struct TestArchiveServer {
    addr: std::net::SocketAddr,
    state: Arc<Mutex<ServerState>>,
    _thread: std::thread::JoinHandle<()>,
    /// Every request's range `(start, end)` (inclusive), in the order
    /// served (A1's integration tests count how many starts are `0` — the
    /// initial header + root directory read; fix round 2's G1/G2 tests
    /// need the full range to find and corrupt a specific tile's exact
    /// bytes, and to prove a second leaf-directory request happened).
    requests: Arc<Mutex<Vec<(u64, u64)>>>,
}

impl TestArchiveServer {
    /// Serve `bytes` with a constant ETag (or none).
    pub fn start(bytes: Vec<u8>) -> Self {
        Self::start_with_etags(bytes, vec![None])
    }

    /// Serve `bytes`, answering the `i`-th request served (0-based) with
    /// `etags[min(i, etags.len() - 1)]`. Used to simulate the archive
    /// changing mid-request (contracts §4: "archive changed underneath a
    /// cached directory").
    pub fn start_with_etags(bytes: Vec<u8>, etags: Vec<Option<String>>) -> Self {
        let server = tiny_http::Server::http("127.0.0.1:0").expect("bind test server");
        let addr = server.server_addr().to_ip().expect("ip address");
        let state = Arc::new(Mutex::new(ServerState {
            bytes,
            etags,
            fail: false,
            fail_start: None,
        }));
        let requests_served = Arc::new(AtomicU64::new(0));
        let requests = Arc::new(Mutex::new(Vec::new()));

        let thread_state = state.clone();
        let thread_requests = requests.clone();
        let thread = std::thread::spawn(move || {
            for request in server.incoming_requests() {
                serve_one(request, &thread_state, &requests_served, &thread_requests);
            }
        });

        Self {
            addr,
            state,
            _thread: thread,
            requests,
        }
    }

    pub fn url(&self) -> String {
        format!("http://{}/archive.pmtiles", self.addr)
    }

    pub fn replace_bytes(&self, bytes: Vec<u8>) {
        self.state.lock().unwrap().bytes = bytes;
    }

    /// Answer every request from now on with `etag` — simulating the
    /// archive being replaced upstream (a new validator) without its header
    /// bytes changing (same content hash, so the same manifest `v`).
    pub fn set_etag(&self, etag: &str) {
        self.state.lock().unwrap().etags = vec![Some(etag.to_string())];
    }

    /// Fail every request from now on with a `500` (fix round 2 case (e)).
    pub fn fail_every_request(&self) {
        self.state.lock().unwrap().fail = true;
    }

    /// Answer a `416` (Range Not Satisfiable — what a real object store
    /// answers for a range past its current length) for any request whose
    /// range starts at exactly `start`, regardless of the archive's actual
    /// length — a status error on one specific read (fix round 3 H2: a
    /// tile's data offset is unreachable while its leaf directory, at a
    /// different offset, is still served normally with a matching
    /// validator).
    pub fn fail_range_starting_at(&self, start: u64) {
        self.state.lock().unwrap().fail_start = Some(start);
    }

    /// How many requests have asked for a range starting at byte `0` — the
    /// initial header + root directory read (A1's integration tests: "two
    /// different tiles of one archive -> exactly ONE request for bytes
    /// 0..16383 in total").
    pub fn initial_read_count(&self) -> usize {
        self.requests
            .lock()
            .unwrap()
            .iter()
            .filter(|&&(start, _)| start == 0)
            .count()
    }

    /// Every request's range start, in the order served.
    pub fn request_starts(&self) -> Vec<u64> {
        self.requests
            .lock()
            .unwrap()
            .iter()
            .map(|&(s, _)| s)
            .collect()
    }

    /// Every request's full `(start, end)` range (inclusive), in the order
    /// served.
    pub fn request_ranges(&self) -> Vec<(u64, u64)> {
        self.requests.lock().unwrap().clone()
    }
}

fn serve_one(
    request: tiny_http::Request,
    state: &Arc<Mutex<ServerState>>,
    count: &Arc<AtomicU64>,
    requests: &Arc<Mutex<Vec<(u64, u64)>>>,
) {
    let range_header = request
        .headers()
        .iter()
        .find(|h| h.field.equiv("range"))
        .map(|h| h.value.as_str().to_string());

    let index = count.fetch_add(1, Ordering::SeqCst) as usize;
    let guard = state.lock().unwrap();
    if guard.fail {
        drop(guard);
        let _ = request.respond(tiny_http::Response::empty(500));
        return;
    }
    let bytes = &guard.bytes;
    let etag = guard
        .etags
        .get(index)
        .or_else(|| guard.etags.last())
        .cloned()
        .flatten();

    let Some(range) = range_header.and_then(|h| parse_range(&h, bytes.len())) else {
        let _ = request.respond(tiny_http::Response::empty(400));
        return;
    };
    let (start, end) = range;
    requests.lock().unwrap().push((start as u64, end as u64));
    if guard.fail_start == Some(start as u64) {
        drop(guard);
        // 416 Range Not Satisfiable: what a real object store answers for
        // a range past its current length (fix round 3 H2).
        let _ = request.respond(tiny_http::Response::empty(416));
        return;
    }
    let slice = bytes[start..=end].to_vec();
    let total = bytes.len();
    drop(guard);

    let mut resp = tiny_http::Response::from_data(slice).with_status_code(206);
    resp.add_header(
        format!("Content-Range: bytes {start}-{end}/{total}")
            .parse::<tiny_http::Header>()
            .unwrap(),
    );
    if let Some(etag) = etag {
        resp.add_header(
            format!("ETag: {etag}")
                .parse::<tiny_http::Header>()
                .unwrap(),
        );
    }
    let _ = request.respond(resp);
}

/// Parse a `bytes=start-end` range header, clamped to `len`.
fn parse_range(header: &str, len: usize) -> Option<(usize, usize)> {
    let rest = header.strip_prefix("bytes=")?;
    let (start_s, end_s) = rest.split_once('-')?;
    let start: usize = start_s.parse().ok()?;
    let end: usize = if end_s.is_empty() {
        len.saturating_sub(1)
    } else {
        end_s.parse().ok()?
    };
    if start >= len {
        return None;
    }
    Some((start, end.min(len.saturating_sub(1))))
}

struct FakeS3State {
    body: Vec<u8>,
    etag: String,
    fail: bool,
}

/// A localhost HTTP server standing in for S3's `GetObject`, for testing the
/// manifest's S3 path offline: answers a plain `GET /{bucket}/{key}` with a
/// body and `ETag`, honours `If-None-Match` with a `304`, and can be told to
/// fail every request with a `500` instead.
pub struct FakeS3 {
    addr: std::net::SocketAddr,
    state: Arc<Mutex<FakeS3State>>,
    _thread: std::thread::JoinHandle<()>,
}

impl FakeS3 {
    pub fn start(body: Vec<u8>, etag: &str) -> Self {
        let server = tiny_http::Server::http("127.0.0.1:0").expect("bind fake S3 server");
        let addr = server.server_addr().to_ip().expect("ip address");
        let state = Arc::new(Mutex::new(FakeS3State {
            body,
            etag: etag.to_string(),
            fail: false,
        }));

        let thread_state = state.clone();
        let thread = std::thread::spawn(move || {
            for request in server.incoming_requests() {
                fake_s3_serve_one(request, &thread_state);
            }
        });

        Self {
            addr,
            state,
            _thread: thread,
        }
    }

    pub fn endpoint_url(&self) -> String {
        format!("http://{}", self.addr)
    }

    pub fn set_body(&self, body: Vec<u8>, etag: &str) {
        let mut guard = self.state.lock().unwrap();
        guard.body = body;
        guard.etag = etag.to_string();
    }

    pub fn set_fail(&self, fail: bool) {
        self.state.lock().unwrap().fail = fail;
    }
}

fn fake_s3_serve_one(request: tiny_http::Request, state: &Arc<Mutex<FakeS3State>>) {
    let inm = request
        .headers()
        .iter()
        .find(|h| h.field.equiv("if-none-match"))
        .map(|h| h.value.as_str().to_string());

    let guard = state.lock().unwrap();
    if guard.fail {
        let _ = request.respond(tiny_http::Response::empty(500));
        return;
    }
    if inm.as_deref() == Some(guard.etag.as_str()) {
        let mut resp = tiny_http::Response::empty(304);
        resp.add_header(
            format!("ETag: {}", guard.etag)
                .parse::<tiny_http::Header>()
                .unwrap(),
        );
        let _ = request.respond(resp);
        return;
    }
    let mut resp = tiny_http::Response::from_data(guard.body.clone()).with_status_code(200);
    resp.add_header(
        format!("ETag: {}", guard.etag)
            .parse::<tiny_http::Header>()
            .unwrap(),
    );
    let _ = request.respond(resp);
}

/// An `aws_sdk_s3::Client` pointed at a [`FakeS3`] server: path-style
/// addressing (the server has no per-bucket subdomains) and static dummy
/// credentials (the server never checks the signature).
pub async fn fake_s3_client(endpoint_url: &str) -> aws_sdk_s3::Client {
    let config = aws_sdk_s3::config::Builder::new()
        .behavior_version(aws_sdk_s3::config::BehaviorVersion::latest())
        .region(aws_sdk_s3::config::Region::new("us-east-1"))
        .credentials_provider(aws_sdk_s3::config::Credentials::new(
            "test", "test", None, None, "test",
        ))
        .endpoint_url(endpoint_url)
        .force_path_style(true)
        .build();
    aws_sdk_s3::Client::from_conf(config)
}

/// An address nothing is listening on, for simulating an unreachable origin.
/// Binds an ephemeral port and immediately drops the listener, so a
/// connection attempt is refused rather than hanging.
pub fn unreachable_addr() -> String {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind ephemeral port");
    let addr = listener.local_addr().expect("local addr");
    drop(listener);
    format!("http://{addr}/archive.pmtiles")
}

/// Write `json` to a fresh temp file and return its path. The containing
/// directory is never cleaned up; tests run in a fresh process-wide temp
/// subdirectory per call, which is acceptable for a short-lived test binary.
pub fn write_manifest(json: &serde_json::Value) -> std::path::PathBuf {
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let n = COUNTER.fetch_add(1, Ordering::Relaxed);
    let mut path = std::env::temp_dir();
    path.push(format!(
        "pmtiles-gateway-it-{}-{n}.json",
        std::process::id()
    ));
    std::fs::write(&path, serde_json::to_vec(json).unwrap()).expect("write manifest");
    path
}

/// The manifest `v` a real archive's bytes hash to (contracts §3), for
/// building a manifest entry that will pass the gateway's header-hash check.
pub fn archive_version(bytes: &[u8]) -> String {
    pmtiles_gateway::archive::header_hash(bytes).expect("archive header should be present")
}

/// A `State` backed by a manifest file, with its manifest already loaded.
/// `HEADER_CACHE_ENTRIES` default (512) applies; see
/// [`state_from_manifest_with_header_cache`] to control it.
pub async fn state_from_manifest(
    json: &serde_json::Value,
) -> (pmtiles_gateway::State, std::path::PathBuf) {
    state_from_manifest_with_header_cache(json, 512).await
}

/// Like [`state_from_manifest`], with the A1 header-cache entry bound set
/// explicitly (`0` disables it — today's behaviour).
pub async fn state_from_manifest_with_header_cache(
    json: &serde_json::Value,
    header_cache_entries: u64,
) -> (pmtiles_gateway::State, std::path::PathBuf) {
    let path = write_manifest(json);
    let state = pmtiles_gateway::State::new(
        pmtiles_gateway::manifest::ManifestSource::File(path.clone()),
        1,
        header_cache_entries,
        pmtiles_gateway::build_http_client(),
    )
    // Every fixture server in these tests is a plain-http localhost server;
    // production always requires `https://` (see `State`'s own docs on this
    // method for why this is safe).
    .allow_insecure_archive_urls_for_tests();
    state.manifest.refresh().await;
    (state, path)
}

/// A `State` whose manifest has never loaded (points at a file that does
/// not exist, and is never refreshed).
pub fn state_without_a_manifest() -> pmtiles_gateway::State {
    let mut path = std::env::temp_dir();
    path.push("pmtiles-gateway-it-no-such-manifest.json");
    pmtiles_gateway::State::new(
        pmtiles_gateway::manifest::ManifestSource::File(path),
        1,
        512,
        pmtiles_gateway::build_http_client(),
    )
}
