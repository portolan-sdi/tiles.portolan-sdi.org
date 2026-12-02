//! The directory cache (contracts §4): bounded by bytes, keyed by `(u, v)`.
//!
//! `pmtiles::SharedMokaCache` already gives one byte-bounded store shared by
//! several archives' directory caches, but each archive needs its own
//! [`pmtiles::MokaCache`] handle (they are what keeps directories of different
//! archives apart), and `MokaCache` is not `Clone`. [`DirCaches`] keeps one
//! handle per `(u, v)` alive across requests — wrapped in [`SharedDirCache`],
//! which *is* cheaply cloneable — so repeated lookups against the same archive
//! version actually hit the cache instead of minting a fresh, empty one every
//! request.

use std::collections::HashMap;
use std::future::Future;
use std::sync::{Arc, Mutex};

use pmtiles::{DirEntry, Directory, DirectoryCache, MokaCache, PmtResult, SharedMokaCache, TileId};

/// A [`pmtiles::MokaCache`] handle that can be cloned and handed to several
/// readers of the same archive version.
#[derive(Clone)]
pub struct SharedDirCache(Arc<MokaCache>);

impl DirectoryCache for SharedDirCache {
    fn get_dir_entry_or_insert(
        &self,
        offset: u64,
        tile_id: TileId,
        fetcher: impl Future<Output = PmtResult<Directory>> + Send,
    ) -> impl Future<Output = PmtResult<Option<DirEntry>>> + Send {
        self.0.get_dir_entry_or_insert(offset, tile_id, fetcher)
    }
}

impl SharedDirCache {
    /// The underlying handle, so a test can prove two [`SharedDirCache`]s
    /// are (or are not) backed by the same cache via `Arc::ptr_eq` — e.g.
    /// to prove `drop_entry` actually dropped it, not just that the
    /// response happened to be the right status.
    pub fn inner(&self) -> &Arc<MokaCache> {
        &self.0
    }
}

/// Per-process directory cache, bounded by bytes and keyed by `(u, v)`.
pub struct DirCaches {
    shared: SharedMokaCache,
    entries: Mutex<HashMap<(String, String), SharedDirCache>>,
}

impl DirCaches {
    /// `max_bytes` is `DIRECTORY_CACHE_MB` (default 64) converted to bytes.
    pub fn new(max_bytes: u64) -> Self {
        Self {
            shared: SharedMokaCache::with_max_bytes(max_bytes),
            entries: Mutex::new(HashMap::new()),
        }
    }

    /// The directory cache to use for archive `u` at version `v`, and
    /// whether this is the first time this process has asked for this exact
    /// `(u, v)` — a genuine directory-cache miss, as opposed to a request
    /// reusing an already-warm handle.
    ///
    /// Reuses the existing handle for this exact `(u, v)` pair if there is
    /// one. A version that no longer matches what's cached is simply a
    /// different key, so it is never reused — satisfying contracts §4's "an
    /// entry whose `v` no longer matches the manifest is never used" without
    /// any extra bookkeeping.
    pub fn for_archive(&self, u: &str, v: &str) -> (SharedDirCache, bool) {
        let key = (u.to_string(), v.to_string());
        let mut guard = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(cache) = guard.get(&key) {
            return (cache.clone(), false);
        }
        let cache = SharedDirCache(Arc::new(self.shared.new_cache()));
        guard.insert(key, cache.clone());
        (cache, true)
    }

    /// Drop the cached directory for `(u, v)`.
    ///
    /// Called when the archive reader reports [`pmtiles::PmtError::SourceModified`]
    /// (contracts §4: "archive changed underneath a cached directory ... after
    /// dropping the cached directory"): the bytes this cache's entries were
    /// built from are now suspect, so the next request for this version
    /// starts over rather than risk replaying a leaf directory against
    /// content that may have moved under it.
    pub fn drop_entry(&self, u: &str, v: &str) {
        let key = (u.to_string(), v.to_string());
        let mut guard = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        guard.remove(&key);
    }

    /// Discard cache handles for `(u, v)` pairs no longer present in the
    /// current manifest, so the handle map does not grow forever as archives
    /// are republished (changing `v`) or retired over a long-running process.
    /// The byte-bounded store itself (`shared`) ages out its own entries by
    /// its own LRU policy regardless; this only bounds the number of distinct
    /// `(u, v)` handles kept alive.
    pub fn retain(&self, live: &std::collections::HashSet<(String, String)>) {
        let mut guard = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        guard.retain(|key, _| live.contains(key));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reuses_the_handle_for_the_same_u_and_v() {
        let caches = DirCaches::new(1024 * 1024);
        let (a, a_new) = caches.for_archive("https://example/a.pmtiles", "v1");
        let (b, b_new) = caches.for_archive("https://example/a.pmtiles", "v1");
        assert!(Arc::ptr_eq(&a.0, &b.0));
        assert!(a_new, "first lookup is a miss");
        assert!(!b_new, "second lookup reuses the handle");
    }

    #[test]
    fn a_different_version_gets_a_different_handle() {
        let caches = DirCaches::new(1024 * 1024);
        let (a, _) = caches.for_archive("https://example/a.pmtiles", "v1");
        let (b, is_new) = caches.for_archive("https://example/a.pmtiles", "v2");
        assert!(!Arc::ptr_eq(&a.0, &b.0));
        assert!(is_new);
    }

    #[test]
    fn drop_entry_forces_a_fresh_handle() {
        let caches = DirCaches::new(1024 * 1024);
        let (a, _) = caches.for_archive("https://example/a.pmtiles", "v1");
        caches.drop_entry("https://example/a.pmtiles", "v1");
        let (b, is_new) = caches.for_archive("https://example/a.pmtiles", "v1");
        assert!(!Arc::ptr_eq(&a.0, &b.0));
        assert!(is_new);
    }

    #[test]
    fn retain_prunes_handles_not_in_the_live_set() {
        let caches = DirCaches::new(1024 * 1024);
        let (a, _) = caches.for_archive("https://example/a.pmtiles", "v1");
        let (_b, _) = caches.for_archive("https://example/b.pmtiles", "v1");
        let mut live = std::collections::HashSet::new();
        live.insert(("https://example/a.pmtiles".to_string(), "v1".to_string()));
        caches.retain(&live);
        let (a2, a2_new) = caches.for_archive("https://example/a.pmtiles", "v1");
        assert!(Arc::ptr_eq(&a.0, &a2.0), "a's handle should survive");
        assert!(!a2_new);
        let (_b2, b2_new) = caches.for_archive("https://example/b.pmtiles", "v1");
        assert!(b2_new, "b should have been re-created after pruning");
    }
}
