//! A1 (issue #4): an in-process cache of the initial read (header + root
//! directory), so a warm instance does not re-read bytes `0..16384` from the
//! publisher on every request the way `pmtiles::AsyncPmTilesReader`'s
//! constructor otherwise would.
//!
//! Keyed exactly like the existing leaf-directory cache (`dircache.rs`):
//! archive URL `u` + manifest version `v`. Bounded by entry count (not
//! bytes, since every entry is at most `pmtiles`'s own 16 KiB initial-read
//! limit): `HEADER_CACHE_ENTRIES`, default 512, `0` disables the cache
//! entirely. Worst case 512 x 16 KiB ~= 8 MiB.
//!
//! # Correctness (contracts §4 / brief A1.4)
//!
//! `pmtiles` detects an archive changing mid-request by comparing an
//! upstream validator (`BackendResponse::data_version_string` — the ETag,
//! falling back to `Last-Modified`; see `pmtiles::backends::http::HttpBackend::read`)
//! captured on the reader's *first* read (offset 0) against the validator on
//! every later read of that same reader (`AsyncPmTilesReader::read_exact_unmodified`
//! in `pmtiles`'s `async_reader.rs`); a mismatch is `PmtError::SourceModified`.
//!
//! [`HeaderCachingBackend`] makes a cache *hit* answer the offset-0 read with
//! the STORED validator (not a fresh one), so that comparison keeps
//! happening across requests, not just within one: if the archive changes
//! between when an entry was cached and the current request's later reads
//! (leaf directory, tile), `pmtiles` still raises `SourceModified` on this
//! request, exactly as if the header had been read fresh. The caller
//! (`lib.rs`) must drop both this cache's and the directory cache's entries
//! for the archive when that happens, so the next request starts over.
//!
//! An entry is only ever constructed with a validator present: an upstream
//! that gives none is never cached (there would be nothing to compare later
//! reads against, so caching it would silently defeat the check above).

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use bytes::Bytes;
use moka::sync::Cache;
use pmtiles::{AsyncBackend, BackendResponse, PmtResult};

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

    /// Drop the cached entry for `(u, v)` (contracts §4 / brief A1.4: called
    /// alongside `DirCaches::drop_entry` when an archive change is
    /// detected).
    pub fn drop_entry(&self, u: &str, v: &str) {
        if let Some(cache) = &self.cache {
            cache.invalidate(&(u.to_string(), v.to_string()));
        }
    }

    /// Discard entries for `(u, v)` pairs no longer present in the current
    /// manifest (brief A1.6) — the same cleanup `DirCaches::retain` performs,
    /// called from the same place (`State::prune_caches`, after each
    /// manifest refresh). The cache's own entry-count bound is the backstop
    /// regardless (LRU eviction), so this only keeps it from holding stale
    /// handles for archives that are no longer live between refreshes.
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

/// `HEADER_CACHE_ENTRIES`, default 512 (brief A1.2). Validated the same way
/// as the existing `DIRECTORY_CACHE_MB`: parsed as `u64`, falling back to the
/// default on anything unset or unparsable.
pub fn header_cache_entries_from_env() -> u64 {
    std::env::var("HEADER_CACHE_ENTRIES")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(512)
}

/// Wraps an [`AsyncBackend`], serving the offset-0 read (header + root
/// directory) from a [`CachedHeader`] when one was found for this request's
/// `(u, v)`, and otherwise delegating it and capturing what came back (for
/// the caller to store, once it has checked the result against the
/// manifest — never stored by this type itself; see `lib.rs::read_tile`).
///
/// Also times every read for `Server-Timing` (brief A2.4): offset-0 timing
/// lands in `hdr_dur` (zero on a cache hit — nothing is awaited), and every
/// other read's duration is pushed, in call order, to `other_reads`. Timing
/// here, at the backend, is what the brief calls for when the reader hides
/// the leaf/tile reads behind one `get_tile` call: the last entry recorded
/// in `other_reads` is the tile-data read when the tile was found, and every
/// entry before it (zero or more) is a leaf-directory read that actually
/// went upstream (one already served from `pmtiles`'s own directory cache
/// never reaches this backend at all, so it is correctly never counted).
pub struct HeaderCachingBackend<B> {
    inner: B,
    cached: Option<Arc<CachedHeader>>,
    captured: CapturedInitialRead,
    hdr_dur: Arc<Mutex<Duration>>,
    other_reads: Arc<Mutex<Vec<Duration>>>,
}

impl<B> HeaderCachingBackend<B> {
    pub fn new(
        inner: B,
        cached: Option<Arc<CachedHeader>>,
        captured: CapturedInitialRead,
        hdr_dur: Arc<Mutex<Duration>>,
        other_reads: Arc<Mutex<Vec<Duration>>>,
    ) -> Self {
        Self {
            inner,
            cached,
            captured,
            hdr_dur,
            other_reads,
        }
    }
}

impl<B: AsyncBackend + Sync + Send> AsyncBackend for HeaderCachingBackend<B> {
    async fn read(&self, offset: u64, length: usize) -> PmtResult<BackendResponse> {
        if offset != 0 {
            let start = Instant::now();
            let response = self.inner.read(offset, length).await?;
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
}
