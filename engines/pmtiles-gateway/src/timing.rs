//! A2 (issue #4): per-read timings — a `Server-Timing` response header
//! (contracts §4 amendment) plus one structured `tracing` line for a slow
//! request.
//!
//! Fixed tokens and numbers only ever go into [`Timings::header_value`]: it
//! must never carry a URL, host name, tileset ID or error text (brief
//! A2.1) — those are for the `tracing` line only (brief A2.3), which this
//! module does not emit itself (the tileset ID is request-specific and
//! lives in `lib.rs`, next to the manifest entry it names).

use std::time::Duration;

/// A request's handler time at or above this gets one structured `tracing`
/// line (brief A2.3); the gateway logs nothing for a faster request.
pub const SLOW_REQUEST_MS: u64 = 1000;

/// Per-read timings for one request, gathered at the backend-wrapper level
/// (`headercache::HeaderCachingBackend`) because `pmtiles::AsyncPmTilesReader::get_tile`
/// hides the leaf-directory and tile-data reads behind one call.
#[derive(Debug, Default, Clone)]
pub struct Timings {
    /// The initial (header + root directory) read: zero when served from
    /// the A1 cache (`hit == true`), otherwise the real upstream read's
    /// duration.
    pub hdr_dur: Duration,
    pub hdr_hit: bool,
    /// How many leaf-directory reads actually went upstream (one served
    /// from `pmtiles`'s own directory cache is never counted — see
    /// `headercache`'s module docs) and how long they took in total.
    pub leaf_count: usize,
    pub leaf_dur: Duration,
    /// The tile-data read, `None` when no tile-data read happened (the
    /// directory walk itself found the tile absent).
    pub tile_dur: Option<Duration>,
    /// Decompression, `None` when no tile was read.
    pub dec_dur: Option<Duration>,
    /// Fix round 1: whether a cache-served initial read was discarded for
    /// not being validated this request, and the response was decided by
    /// one uncached retry instead — these are the retry's own timings.
    pub retried: bool,
}

impl Timings {
    /// Build from the backend's recorded reads: `other_reads` holds, in
    /// call order, every non-header read's duration. Leaf-directory reads
    /// always precede the tile-data read (a single, sequential await
    /// chain), so when `tile_found` the last entry is the tile read and
    /// every other entry is a leaf-directory read; when the tile was not
    /// found, the directory walk itself discovered that, so no entry is a
    /// tile read.
    pub fn from_reads(
        hdr_dur: Duration,
        hdr_hit: bool,
        mut other_reads: Vec<Duration>,
        tile_found: bool,
    ) -> Self {
        let tile_dur = if tile_found { other_reads.pop() } else { None };
        Self {
            hdr_dur,
            hdr_hit,
            leaf_count: other_reads.len(),
            leaf_dur: other_reads.into_iter().sum(),
            tile_dur,
            dec_dur: None,
            retried: false,
        }
    }

    #[must_use]
    pub fn with_dec_dur(mut self, dec_dur: Duration) -> Self {
        self.dec_dur = Some(dec_dur);
        self
    }

    /// Mark these as a retry's timings (fix round 1): a cache-served
    /// attempt was discarded for not being validated this request, and the
    /// response was decided by one uncached retry instead.
    #[must_use]
    pub fn with_retried(mut self) -> Self {
        self.retried = true;
        self
    }

    /// The `Server-Timing` header value (contracts §4 amendment / brief
    /// A2.1): `hdr` and `leaf` always present (`leaf`'s `desc` is the count
    /// that went upstream, even when that count is `0`); `tile` and `dec`
    /// only when that step happened; `total` always present; `retry` last,
    /// only when a cache-served attempt was discarded and retried uncached
    /// (fix round 1).
    pub fn header_value(&self, total: Duration) -> String {
        let mut parts = Vec::with_capacity(6);
        if self.hdr_hit {
            parts.push("hdr;dur=0;desc=\"hit\"".to_string());
        } else {
            parts.push(format!("hdr;dur={}", ms(self.hdr_dur)));
        }
        parts.push(format!(
            "leaf;dur={};desc=\"{}\"",
            ms(self.leaf_dur),
            self.leaf_count
        ));
        if let Some(d) = self.tile_dur {
            parts.push(format!("tile;dur={}", ms(d)));
        }
        if let Some(d) = self.dec_dur {
            parts.push(format!("dec;dur={}", ms(d)));
        }
        parts.push(format!("total;dur={}", ms(total)));
        if self.retried {
            parts.push("retry;desc=\"1\"".to_string());
        }
        parts.join(", ")
    }
}

/// Milliseconds, at most one decimal (brief A2.1).
fn ms(d: Duration) -> String {
    format!("{:.1}", d.as_secs_f64() * 1000.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hit_is_dur_zero_with_the_hit_token() {
        let t = Timings::from_reads(Duration::from_millis(50), true, vec![], false);
        assert_eq!(
            t.header_value(Duration::from_millis(1)),
            "hdr;dur=0;desc=\"hit\", leaf;dur=0.0;desc=\"0\", total;dur=1.0"
        );
    }

    #[test]
    fn miss_reports_the_real_header_duration() {
        let t = Timings::from_reads(Duration::from_micros(2500), false, vec![], false);
        assert_eq!(
            t.header_value(Duration::from_millis(3)),
            "hdr;dur=2.5, leaf;dur=0.0;desc=\"0\", total;dur=3.0"
        );
    }

    #[test]
    fn a_found_tile_splits_the_last_read_off_as_tile() {
        let reads = vec![Duration::from_millis(10), Duration::from_millis(20)];
        let t = Timings::from_reads(Duration::ZERO, true, reads, true);
        assert_eq!(t.leaf_count, 1);
        assert_eq!(t.leaf_dur, Duration::from_millis(10));
        assert_eq!(t.tile_dur, Some(Duration::from_millis(20)));
    }

    #[test]
    fn an_absent_tile_treats_every_read_as_leaf() {
        let reads = vec![Duration::from_millis(10), Duration::from_millis(20)];
        let t = Timings::from_reads(Duration::ZERO, true, reads, false);
        assert_eq!(t.leaf_count, 2);
        assert_eq!(t.leaf_dur, Duration::from_millis(30));
        assert_eq!(t.tile_dur, None);
    }

    #[test]
    fn tile_and_dec_are_omitted_when_absent() {
        let t = Timings::from_reads(Duration::ZERO, true, vec![], false);
        let header = t.header_value(Duration::from_millis(5));
        assert!(!header.contains("tile;"));
        assert!(!header.contains("dec;"));
    }

    #[test]
    fn the_full_header_matches_a_strict_fixed_token_regex() {
        let t = Timings::from_reads(
            Duration::from_millis(12),
            false,
            vec![Duration::from_millis(3)],
            true,
        )
        .with_dec_dur(Duration::from_micros(400));
        let header = t.header_value(Duration::from_millis(20));
        let re = strict_header_regex();
        assert!(re.is_match(&header), "{header}");
    }

    #[test]
    fn a_retry_appends_the_retry_token_last() {
        let t = Timings::from_reads(Duration::from_millis(1), false, vec![], false).with_retried();
        let header = t.header_value(Duration::from_millis(5));
        assert!(header.ends_with(", retry;desc=\"1\""), "{header}");
        assert!(strict_header_regex().is_match(&header), "{header}");
    }

    #[test]
    fn no_retry_omits_the_retry_token() {
        let t = Timings::from_reads(Duration::from_millis(1), false, vec![], false);
        assert!(!t.header_value(Duration::from_millis(5)).contains("retry"));
    }

    fn strict_header_regex() -> regex_lite::Regex {
        regex_lite::Regex::new(
            r#"^hdr;dur=\d+(\.\d)?(;desc="hit")?, leaf;dur=\d+(\.\d)?;desc="\d+", (tile;dur=\d+(\.\d)?, )?(dec;dur=\d+(\.\d)?, )?total;dur=\d+(\.\d)?(, retry;desc="1")?$"#,
        )
        .unwrap()
    }
}
