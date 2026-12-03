//! Lambda Function URL entry point: wraps [`pmtiles_gateway::handle`] with
//! `lambda_http`. Build for the Lambda execution target with:
//!
//! ```sh
//! cargo lambda build --release --arm64 --bin lambda
//! ```
//!
//! (not run in this environment — see the crate README).

use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
use http_body_util::Full;
use lambda_http::{Error, Request, run, service_fn};
use pmtiles_gateway::headercache::header_cache_entries_from_env;
use pmtiles_gateway::{
    State, build_http_client, directory_cache_mb_from_env, gateway_region_from_env,
    manifest_source_from_env,
};

fn init_tracing() {
    use tracing_subscriber::EnvFilter;
    let _ = tracing_subscriber::fmt()
        .json()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .try_init();
}

#[tokio::main]
async fn main() -> Result<(), Error> {
    init_tracing();

    let source = manifest_source_from_env()
        .await
        .expect("MANIFEST_BUCKET + MANIFEST_KEY (or MANIFEST_PATH) must be set");
    let state = Arc::new(
        State::new(
            source,
            directory_cache_mb_from_env(),
            header_cache_entries_from_env(),
            build_http_client(),
        )
        .with_gateway_region(gateway_region_from_env()),
    );

    // Cold-start load. A failure here is logged by `refresh` itself and
    // leaves `state` with no manifest, so every request answers 503
    // (contracts §3) until a background refresh succeeds.
    state.manifest.refresh().await;
    state.prune_caches().await;

    // Background refresh, off the request path (contracts §3).
    {
        let state = state.clone();
        tokio::spawn(async move {
            let mut interval = pmtiles_gateway::refresh::refresh_interval(Duration::from_secs(60));
            interval.tick().await; // the first tick fires immediately; already loaded above.
            loop {
                interval.tick().await;
                state.manifest.refresh().await;
                state.prune_caches().await;
            }
        });
    }

    run(service_fn(move |req: Request| {
        let state = state.clone();
        async move {
            let resp = pmtiles_gateway::handle(req, &state).await;
            let (parts, body) = resp.into_parts();
            Ok::<_, std::convert::Infallible>(http::Response::from_parts(
                parts,
                Full::new(Bytes::from(body)),
            ))
        }
    }))
    .await
}
