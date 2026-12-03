//! Development server: the same [`pmtiles_gateway::handle`] behind a small
//! synchronous HTTP server, for running against a manifest file (see the
//! crate README). `PORT` (default 8080) selects the listen port.

use std::sync::Arc;
use std::time::Duration;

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
async fn main() {
    init_tracing();

    let source = manifest_source_from_env()
        .await
        .expect("MANIFEST_PATH (or MANIFEST_BUCKET + MANIFEST_KEY) must be set");
    let state = Arc::new(
        State::new(
            source,
            directory_cache_mb_from_env(),
            header_cache_entries_from_env(),
            build_http_client(),
        )
        .with_gateway_region(gateway_region_from_env()),
    );

    state.manifest.refresh().await;
    state.prune_caches().await;
    if state.manifest.current().await.is_none() {
        tracing::warn!("no manifest loaded yet; every request will answer 503 until one does");
    }

    // Background refresh, off the request path (contracts §3).
    {
        let state = state.clone();
        tokio::spawn(async move {
            let mut interval = pmtiles_gateway::refresh::refresh_interval(Duration::from_secs(60));
            interval.tick().await; // the first tick fires immediately; the initial load already happened above.
            loop {
                interval.tick().await;
                state.manifest.refresh().await;
                state.prune_caches().await;
            }
        });
    }

    let port: u16 = std::env::var("PORT")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(8080);
    let server = tiny_http::Server::http(("127.0.0.1", port)).expect("failed to bind local server");
    tracing::info!(port, "pmtiles-gateway local server listening");

    let runtime = tokio::runtime::Handle::current();
    tokio::task::spawn_blocking(move || {
        loop {
            match server.recv() {
                Ok(request) => {
                    let state = state.clone();
                    let req = to_http_request(&request);
                    let resp = runtime.block_on(pmtiles_gateway::handle(req, &state));
                    respond(request, resp);
                }
                Err(err) => {
                    tracing::error!(event = "local_server_accept_failed", error = %err);
                }
            }
        }
    })
    .await
    .expect("local server task panicked");
}

/// Convert an incoming `tiny_http::Request` into the plain `http::Request`
/// `handle` expects. Only what `handle` reads is carried over: method, path
/// (with query string, though no route uses one), and `If-None-Match`.
fn to_http_request(req: &tiny_http::Request) -> http::Request<()> {
    let method =
        http::Method::from_bytes(req.method().as_str().as_bytes()).unwrap_or(http::Method::GET);
    let mut builder = http::Request::builder().method(method).uri(req.url());
    for h in req.headers() {
        if h.field.equiv("if-none-match")
            && let Ok(value) = http::HeaderValue::from_str(h.value.as_str())
        {
            builder = builder.header(http::header::IF_NONE_MATCH, value);
        }
    }
    builder.body(()).unwrap_or_else(|_| http::Request::new(()))
}

/// Send `resp` back over `request`, carrying over every header `handle` set.
fn respond(request: tiny_http::Request, resp: http::Response<Vec<u8>>) {
    let status = resp.status().as_u16();
    let (parts, body) = resp.into_parts();
    let mut out = tiny_http::Response::from_data(body).with_status_code(status);
    for (name, value) in parts.headers.iter() {
        if let Ok(v) = value.to_str()
            && let Ok(header) = format!("{}: {v}", name.as_str()).parse::<tiny_http::Header>()
        {
            out = out.with_header(header);
        }
    }
    if let Err(err) = request.respond(out) {
        tracing::error!(event = "local_server_respond_failed", error = %err);
    }
}
