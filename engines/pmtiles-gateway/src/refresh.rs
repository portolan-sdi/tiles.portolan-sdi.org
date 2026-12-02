//! The background manifest-refresh cadence (contracts §3).
//!
//! Kept separate from `ManifestStore` itself (see its module docs): the
//! "at most every 60 s" policy belongs to whoever drives refreshes, not to
//! the fetch-and-parse primitive. Both `src/bin/lambda.rs` and
//! `src/bin/local.rs` tick on the [`refresh_interval`] built here rather than
//! building their own `tokio::time::interval`, so the one place that decides
//! how a missed tick behaves is tested.

use std::time::Duration;

/// Build the interval the background refresh loop ticks on.
///
/// Missed ticks are skipped, never replayed (contracts §3): a Lambda thawed
/// after an idle hour performs one refresh on waking, not sixty queued-up
/// ones fired back-to-back. `tokio::time::interval`'s default
/// (`MissedTickBehavior::Burst`) is exactly the replay behaviour contracts
/// rules out, so this is the one place that default must never be used.
pub fn refresh_interval(period: Duration) -> tokio::time::Interval {
    let mut interval = tokio::time::interval(period);
    interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    interval
}

#[cfg(test)]
mod tests {
    use super::*;

    /// With the default `Burst` behaviour, ticking once after sleeping past
    /// several periods immediately hands back every missed tick in a row.
    /// `Skip` collapses them to at most one ready tick — proving the
    /// configuration this function applies, not just that the test can tell
    /// the two apart.
    #[tokio::test(start_paused = true)]
    async fn missed_ticks_are_skipped_not_replayed() {
        let mut interval = refresh_interval(Duration::from_millis(10));
        interval.tick().await; // the first tick always fires immediately.

        // Simulate an idle period spanning many ticks (as a thawed Lambda,
        // or a slow refresh, would see).
        tokio::time::advance(Duration::from_millis(1_000)).await;

        // Exactly one tick should be immediately ready...
        tokio::time::timeout(Duration::from_millis(1), interval.tick())
            .await
            .expect("one tick should be ready after the idle period");

        // ...and the next one should NOT be ready yet. If missed ticks had
        // been replayed (the default `Burst` behaviour), dozens more would
        // already be queued and this would resolve instantly too.
        let second = tokio::time::timeout(Duration::from_millis(1), interval.tick()).await;
        assert!(
            second.is_err(),
            "a second tick should not be immediately ready; ticks were replayed in a burst"
        );
    }
}
