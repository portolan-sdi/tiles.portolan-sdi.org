//! A1 (issue #4): an in-process cache of the initial read (header + root
//! directory), so a warm instance does not re-read bytes `0..16384` from the
//! publisher on every request the way `pmtiles::AsyncPmTilesReader`'s
//! constructor otherwise would.
//!
//! Keyed exactly like the existing leaf-directory cache (`dircache.rs`):
//! archive URL `u` + manifest version `v`. Bounded by entry count (not
//! bytes, since every entry is at most `pmtiles`'s own 16 KiB initial-read
//! limit): `HEADER_CACHE_ENTRIES`, default 512, clamped to at most 65,536,
//! `0` disables the cache entirely. Worst case 512 x 16 KiB ~= 8 MiB. The
//! bound is enforced by `moka`'s own admission/eviction policy (a
//! frequency-aware TinyLFU, not a strict LRU — see `moka`'s crate docs);
//! this module only guarantees the *count* stays at or under the limit, not
//! which particular entries moka keeps warm.
//!
//! # Correctness (fix rounds 1-2 — see `issue4-fix-round-1.md` and
//! `issue4-fix-round-2.md`'s invariant, which replaces brief A1.4's
//! "answer exactly what the gateway answers today")
//!
//! `pmtiles` detects an archive changing mid-request by comparing an
//! upstream validator (`BackendResponse::data_version_string` — the ETag,
//! falling back to `Last-Modified`; see `pmtiles::backends::http::HttpBackend::read`)
//! captured on the reader's *first* read (offset 0) against the validator on
//! every later read of that same reader (`AsyncPmTilesReader::read_exact_unmodified`
//! in `pmtiles`'s `async_reader.rs`); a mismatch is `PmtError::SourceModified`.
//! That comparison is silently skipped — not an error — when either side has
//! no validator at all.
//!
//! A cache *hit* answers the offset-0 read with the STORED validator, so the
//! comparison above keeps running against later reads. But that is not
//! enough on its own: if every later read in a request also lacks a
//! validator (R1), or there simply is no later read at all (R3 — e.g. an
//! absent tile resolved entirely from the cached root directory, 204),
//! nothing has actually confirmed the cached header is still good — and
//! round 2's review found a cache-served attempt can also fail outright
//! (any upstream status, a read limit, decompression, a tile-type
//! mismatch — not only `SourceModified`) against an archive that has
//! genuinely moved underneath it, which must not be reported as a plain
//! 502 the way an ordinary failure is (G1).
//!
//! The ruling: a response may be built from a cache-served initial read
//! only if it completed WITHOUT ERROR *and* was validated — at least one
//! later upstream read in the same request carried a validator and the
//! crate found it equal to the stored one. [`HeaderCachingBackend`] records
//! enough for `lib.rs::read_tile` to tell: a hit, a later read with no
//! validator, and whether any later read happened at all; the attempt's
//! own `Result` carries whether it errored at all, of any kind. When the
//! condition is not met, `read_tile` discards the attempt and retries once
//! with the header cache bypassed; only the retry's outcome is the
//! response. On ANY error (G1), it also drops both caches' entries and
//! gets the retry a FRESH leaf-directory handle (G2) — the discarded
//! attempt, or an earlier request under the same now-suspect state, may
//! have populated the old one from content that has since moved, and the
//! crate never polls a leaf-cache hit's fetcher to notice. A successful but
//! unvalidated attempt (R1, R3) drops neither cache and keeps the same
//! handle: nothing says the archive actually changed, and the retry's own
//! fresh initial read re-validates the header for real.
//!
//! An entry is only ever constructed with a validator present on the
//! initial read: an upstream that gives none there is never cached (there
//! would be nothing to compare later reads against at all). Fix round 3
//! H1: that alone is not enough — storing also requires at least one later
//! read to have happened, and every one of them to have carried a
//! validator too (`lib.rs::maybe_store`). Without that, a host that omits
//! validators on later reads but not the first would get cached, then
//! immediately discarded by R1 on the very next request, forever: cache
//! -> R1 discard -> uncached retry -> the retry re-stores under the same
//! loose rule -> repeat, permanently doubling that archive's upstream
//! reads with no signal. An R1 discard (a later read without a validator)
//! now also drops the stored entry itself, so the archive goes back to
//! being read fresh — exactly as if this cache did not exist — until an
//! attempt shows every later read validated.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use bytes::Bytes;
use moka::sync::Cache;
use pmtiles::{AsyncBackend, BackendResponse, PmtResult};

/// The exact read `AsyncPmTilesReader::try_from_source_and_cache` makes to
/// read the header and root directory: offset 0, this many bytes. Not
/// re-exported by the `pmtiles` crate (`MAX_INITIAL_BYTES` in its
/// `header.rs` is `pub(crate)`), so this is pinned to the same number with a
/// citation: `pmtiles-0.28.1/src/header.rs:13` and the read itself at
/// `async_reader.rs:183` (`backend.read(0, MAX_INITIAL_BYTES)`). F2: only a
/// read matching BOTH this length and offset 0 is ever answered from the
/// cache, and only the first such read this backend instance sees — see
/// [`HeaderCachingBackend`].
const CONSTRUCTOR_INITIAL_READ_LEN: usize = 16_384;

/// A genuine (non-cache-hit) offset-0 read's bytes and the upstream
/// validator it came with, if any — captured by [`HeaderCachingBackend`] for
/// `lib.rs::read_tile` to store once it has checked the result.
pub type CapturedInitialRead = Arc<Mutex<Option<(Bytes, Option<String>)>>>;

/// The initial read's bytes and the upstream validator captured with them.
#[derive(Clone)]
pub struct CachedHeader {
    pub bytes: Bytes,
    pub data_version_string: String,
}

/// Per-process cache of [`CachedHeader`]s, keyed by `(u, v)`.
pub struct HeaderCaches {
    /// `None` when `HEADER_CACHE_ENTRIES=0` — today's behaviour (no cache at
    /// all), never partially built.
    cache: Option<Cache<(String, String), Arc<CachedHeader>>>,
}

impl HeaderCaches {
    /// `max_entries` is `HEADER_CACHE_ENTRIES`; `0` disables the cache.
    pub fn new(max_entries: u64) -> Self {
        Self {
            cache: (max_entries > 0).then(|| Cache::new(max_entries)),
        }
    }

    /// The cached initial read for `(u, v)`, if any.
    pub fn get(&self, u: &str, v: &str) -> Option<Arc<CachedHeader>> {
        self.cache.as_ref()?.get(&(u.to_string(), v.to_string()))
    }

    /// Store `entry` for `(u, v)`. A no-op while the cache is disabled.
    pub fn store(&self, u: &str, v: &str, entry: CachedHeader) {
        if let Some(cache) = &self.cache {
            cache.insert((u.to_string(), v.to_string()), Arc::new(entry));
        }
    }

    /// Drop the cached entry for `(u, v)` (fix round 1: called alongside
    /// `DirCaches::drop_entry` specifically for R2 — a detected
    /// `SourceModified` on a cache-served read — never pre-emptively for R1
    /// or R3, whose own retry may simply refresh the entry).
    pub fn drop_entry(&self, u: &str, v: &str) {
        if let Some(cache) = &self.cache {
            cache.invalidate(&(u.to_string(), v.to_string()));
        }
    }

    /// Discard entries for `(u, v)` pairs no longer present in the current
    /// manifest (brief A1.6) — the same cleanup `DirCaches::retain` performs,
    /// called from the same place (`State::prune_caches`, after each
    /// manifest refresh). The entry-count bound (moka's TinyLFU
    /// admission/eviction, not strict LRU) is the backstop regardless; this
    /// only keeps the cache from holding stale handles for archives that are
    /// no longer live between refreshes.
    pub fn retain(&self, live: &std::collections::HashSet<(String, String)>) {
        let Some(cache) = &self.cache else { return };
        let stale: Vec<(String, String)> = cache
            .iter()
            .filter_map(|(k, _)| (!live.contains(&*k)).then(|| (*k).clone()))
            .collect();
        for key in stale {
            cache.invalidate(&key);
        }
    }
}

/// `HEADER_CACHE_ENTRIES`, default 512 (brief A1.2), clamped to at most
/// 65,536 (fix round 1 M6). Validated the same way as the existing
/// `DIRECTORY_CACHE_MB` (parsed as `u64`, falling back to the default on
/// anything unset or unparsable), plus one addition `DIRECTORY_CACHE_MB`
/// does not have: an unparsable (but present) value logs one warning at
/// startup naming the variable — never its value — since that otherwise
/// silently falls back with no signal at all that the operator's setting
/// was ignored.
pub fn header_cache_entries_from_env() -> u64 {
    const DEFAULT: u64 = 512;
    const MAX: u64 = 65_536;
    match std::env::var("HEADER_CACHE_ENTRIES") {
        Err(_) => DEFAULT,
        Ok(raw) => match raw.parse::<u64>() {
            Ok(n) => n.min(MAX),
            Err(_) => {
                tracing::warn!(
                    event = "invalid_env_var",
                    var = "HEADER_CACHE_ENTRIES",
                    "unparsable value; using the default"
                );
                DEFAULT
            }
        },
    }
}

/// Wraps an [`AsyncBackend`], serving the pmtiles constructor's exact
/// initial read — offset 0, length [`CONSTRUCTOR_INITIAL_READ_LEN`], and
/// only the FIRST such read this instance sees (F2, one-shot) — from a
/// [`CachedHeader`] when one was found for this request's `(u, v)`, and
/// otherwise delegating it and capturing what came back (for the caller to
/// store, once it has checked the result against the manifest — never
/// stored by this type itself; see `lib.rs::read_tile`). Any other read,
/// including a second offset-0 read, passes through untouched and is
/// tracked exactly like a leaf-directory or tile-data read.
///
/// Also times every read for `Server-Timing` (brief A2.4) and records,
/// for the correctness invariant above, whether any later (non-header) read
/// came back with no validator at all (`any_read_without_validator`) —
/// `read_tile` uses that, together with whether any later read happened at
/// all, to decide whether a cache-served attempt was actually validated.
pub struct HeaderCachingBackend<B> {
    inner: B,
    cached: Option<Arc<CachedHeader>>,
    captured: CapturedInitialRead,
    hdr_dur: Arc<Mutex<Duration>>,
    other_reads: Arc<Mutex<Vec<Duration>>>,
    any_read_without_validator: Arc<Mutex<bool>>,
    /// F2: whether the one qualifying offset-0 read has already happened.
    consumed: AtomicBool,
}

impl<B> HeaderCachingBackend<B> {
    pub fn new(
        inner: B,
        cached: Option<Arc<CachedHeader>>,
        captured: CapturedInitialRead,
        hdr_dur: Arc<Mutex<Duration>>,
        other_reads: Arc<Mutex<Vec<Duration>>>,
        any_read_without_validator: Arc<Mutex<bool>>,
    ) -> Self {
        Self {
            inner,
            cached,
            captured,
            hdr_dur,
            other_reads,
            any_read_without_validator,
            consumed: AtomicBool::new(false),
        }
    }
}

impl<B: AsyncBackend + Sync + Send> AsyncBackend for HeaderCachingBackend<B> {
    async fn read(&self, offset: u64, length: usize) -> PmtResult<BackendResponse> {
        // F2: only the first read matching the constructor's exact
        // (offset, length) is ever treated as "the" initial read. Short-
        // circuiting means `consumed` is only ever touched for a read that
        // already matches offset and length, so an unrelated read never
        // consumes the one-shot.
        let is_constructor_read = offset == 0
            && length == CONSTRUCTOR_INITIAL_READ_LEN
            && !self.consumed.swap(true, Ordering::SeqCst);

        if !is_constructor_read {
            let start = Instant::now();
            let response = self.inner.read(offset, length).await?;
            if response.data_version_string.is_none() {
                *self
                    .any_read_without_validator
                    .lock()
                    .unwrap_or_else(|e| e.into_inner()) = true;
            }
            self.other_reads
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .push(start.elapsed());
            return Ok(response);
        }

        let start = Instant::now();
        let response = if let Some(cached) = &self.cached {
            BackendResponse {
                bytes: cached.bytes.clone(),
                data_version_string: Some(cached.data_version_string.clone()),
            }
        } else {
            let response = self.inner.read(offset, length).await?;
            let mut guard = self.captured.lock().unwrap_or_else(|e| e.into_inner());
            if guard.is_none() {
                *guard = Some((response.bytes.clone(), response.data_version_string.clone()));
            }
            response
        };
        *self.hdr_dur.lock().unwrap_or_else(|e| e.into_inner()) = start.elapsed();
        Ok(response)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn header(bytes: &[u8], validator: &str) -> CachedHeader {
        CachedHeader {
            bytes: Bytes::copy_from_slice(bytes),
            data_version_string: validator.to_string(),
        }
    }

    #[test]
    fn a_miss_then_a_store_becomes_a_hit() {
        let caches = HeaderCaches::new(8);
        assert!(
            caches.get("https://a", "v1").is_none(),
            "miss before storing"
        );
        caches.store("https://a", "v1", header(b"hdr", "etag1"));
        let cached = caches.get("https://a", "v1").expect("hit after storing");
        assert_eq!(&cached.bytes[..], b"hdr");
        assert_eq!(cached.data_version_string, "etag1");
    }

    #[test]
    fn a_different_v_is_a_different_key() {
        let caches = HeaderCaches::new(8);
        caches.store("https://a", "v1", header(b"hdr1", "etag1"));
        assert!(
            caches.get("https://a", "v2").is_none(),
            "a different version must not reuse the v1 entry"
        );
    }

    #[test]
    fn zero_entries_disables_the_cache() {
        let caches = HeaderCaches::new(0);
        caches.store("https://a", "v1", header(b"hdr", "etag1"));
        assert!(
            caches.get("https://a", "v1").is_none(),
            "0 must behave as if nothing is ever cached"
        );
    }

    #[test]
    fn drop_entry_forces_a_fresh_miss() {
        let caches = HeaderCaches::new(8);
        caches.store("https://a", "v1", header(b"hdr", "etag1"));
        caches.drop_entry("https://a", "v1");
        assert!(caches.get("https://a", "v1").is_none());
    }

    #[test]
    fn retain_prunes_entries_not_in_the_live_set() {
        let caches = HeaderCaches::new(8);
        caches.store("https://a", "v1", header(b"a", "ea"));
        caches.store("https://b", "v1", header(b"b", "eb"));
        let mut live = std::collections::HashSet::new();
        live.insert(("https://a".to_string(), "v1".to_string()));
        caches.retain(&live);
        assert!(caches.get("https://a", "v1").is_some(), "a survives");
        assert!(caches.get("https://b", "v1").is_none(), "b is pruned");
    }

    #[test]
    fn the_bound_is_enforced_by_entry_count() {
        // moka evicts asynchronously via its own housekeeping; `run_pending_tasks`
        // forces it synchronously so the bound is observable without a sleep.
        let caches = HeaderCaches::new(4);
        for i in 0..100 {
            caches.store(
                "https://a",
                &format!("v{i}"),
                header(format!("hdr{i}").as_bytes(), "etag"),
            );
        }
        caches.cache.as_ref().unwrap().run_pending_tasks();
        let len = caches.cache.as_ref().unwrap().entry_count();
        assert!(len <= 4, "expected at most 4 entries, found {len}");
    }

    // --- HeaderCachingBackend (fix round 1 M2) ---------------------------

    /// An in-memory [`AsyncBackend`] that answers every call with canned
    /// bytes and a fixed validator, for exercising `HeaderCachingBackend`
    /// without a real archive or network. Call counting is done by the
    /// test via the `other_reads` snapshot `harness` already returns,
    /// rather than by this backend itself.
    struct CountingBackend {
        validator: Option<String>,
    }

    impl CountingBackend {
        fn new(validator: Option<&str>) -> Self {
            Self {
                validator: validator.map(str::to_string),
            }
        }
    }

    impl AsyncBackend for CountingBackend {
        async fn read(&self, _offset: u64, _length: usize) -> PmtResult<BackendResponse> {
            let response = if let Some(v) = &self.validator {
                BackendResponse::new_with_version(Bytes::from_static(b"x"), v.clone())
            } else {
                BackendResponse::new(Bytes::from_static(b"x"))
            };
            Ok(response)
        }
    }

    #[allow(clippy::type_complexity, reason = "test-only harness return tuple")]
    fn harness(
        inner: CountingBackend,
        cached: Option<Arc<CachedHeader>>,
    ) -> (
        HeaderCachingBackend<CountingBackend>,
        Arc<Mutex<bool>>,
        Arc<Mutex<Vec<Duration>>>,
    ) {
        let captured = Arc::new(Mutex::new(None));
        let hdr_dur = Arc::new(Mutex::new(Duration::ZERO));
        let other_reads = Arc::new(Mutex::new(Vec::new()));
        let any_missing = Arc::new(Mutex::new(false));
        let backend = HeaderCachingBackend::new(
            inner,
            cached,
            captured,
            hdr_dur,
            other_reads.clone(),
            any_missing.clone(),
        );
        (backend, any_missing, other_reads)
    }

    #[tokio::test]
    async fn a_hit_makes_zero_inner_reads_for_the_constructor_read() {
        let inner = CountingBackend::new(Some("e1"));
        let cached = Some(Arc::new(header(b"cached-bytes", "e1")));
        let (backend, _missing, _reads) = harness(inner, cached);

        let resp = backend.read(0, CONSTRUCTOR_INITIAL_READ_LEN).await.unwrap();
        assert_eq!(&resp.bytes[..], b"cached-bytes");
        assert_eq!(resp.data_version_string.as_deref(), Some("e1"));
    }

    #[tokio::test]
    async fn offset_nonzero_always_passes_through() {
        let inner = CountingBackend::new(Some("e1"));
        let cached = Some(Arc::new(header(b"cached-bytes", "e1")));
        let (backend, _missing, reads) = harness(inner, cached);

        backend.read(100, 50).await.unwrap();
        assert_eq!(
            reads.lock().unwrap().len(),
            1,
            "a non-zero offset must go upstream even with a cache hit available"
        );
    }

    #[tokio::test]
    async fn a_second_offset_zero_read_passes_through() {
        let inner = CountingBackend::new(Some("e1"));
        let cached = Some(Arc::new(header(b"cached-bytes", "e1")));
        let (backend, _missing, reads) = harness(inner, cached);

        let first = backend.read(0, CONSTRUCTOR_INITIAL_READ_LEN).await.unwrap();
        assert_eq!(&first.bytes[..], b"cached-bytes", "first is the cache hit");

        let second = backend.read(0, CONSTRUCTOR_INITIAL_READ_LEN).await.unwrap();
        assert_eq!(
            &second.bytes[..],
            b"x",
            "a second offset-0 read must not be served from cache (one-shot consumed)"
        );
        assert_eq!(
            reads.lock().unwrap().len(),
            1,
            "the second offset-0 read must be tracked as an ordinary read, not overwrite hdr timing"
        );
    }

    #[tokio::test]
    async fn a_later_read_with_no_validator_is_flagged() {
        let inner = CountingBackend::new(None); // never returns a validator
        let cached = Some(Arc::new(header(b"cached-bytes", "e1")));
        let (backend, missing, _reads) = harness(inner, cached);

        backend.read(0, CONSTRUCTOR_INITIAL_READ_LEN).await.unwrap(); // the cache hit itself
        assert!(
            !*missing.lock().unwrap(),
            "the cache hit is not a 'later read'"
        );

        backend.read(500, 10).await.unwrap(); // a later read, no validator
        assert!(
            *missing.lock().unwrap(),
            "a later read with no validator must be flagged"
        );
    }

    #[tokio::test]
    async fn a_later_read_with_a_validator_is_not_flagged() {
        let inner = CountingBackend::new(Some("e1"));
        let cached = Some(Arc::new(header(b"cached-bytes", "e1")));
        let (backend, missing, _reads) = harness(inner, cached);

        backend.read(0, CONSTRUCTOR_INITIAL_READ_LEN).await.unwrap();
        backend.read(500, 10).await.unwrap();
        assert!(!*missing.lock().unwrap());
    }

    // --- `header_cache_entries_from_env` (fix round 1 M6) ----------------
    //
    // Serialized by one lock: `std::env::var` is process-wide, and Rust
    // runs tests in parallel threads by default.
    static ENV_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn unset_is_the_default() {
        let _guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        unsafe { std::env::remove_var("HEADER_CACHE_ENTRIES") };
        assert_eq!(header_cache_entries_from_env(), 512);
    }

    #[test]
    fn a_value_over_the_max_is_clamped() {
        let _guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        unsafe { std::env::set_var("HEADER_CACHE_ENTRIES", "999999999") };
        assert_eq!(header_cache_entries_from_env(), 65_536);
        unsafe { std::env::remove_var("HEADER_CACHE_ENTRIES") };
    }

    #[test]
    fn an_unparsable_value_falls_back_to_the_default() {
        let _guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        unsafe { std::env::set_var("HEADER_CACHE_ENTRIES", "not-a-number") };
        assert_eq!(header_cache_entries_from_env(), 512);
        unsafe { std::env::remove_var("HEADER_CACHE_ENTRIES") };
    }

    #[test]
    fn zero_is_kept_as_zero_not_clamped_up() {
        let _guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        unsafe { std::env::set_var("HEADER_CACHE_ENTRIES", "0") };
        assert_eq!(header_cache_entries_from_env(), 0);
        unsafe { std::env::remove_var("HEADER_CACHE_ENTRIES") };
    }
}
