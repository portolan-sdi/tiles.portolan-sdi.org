//! Response helpers: ETags, conditional-request matching, and the headers
//! every response carries (contracts §4).
//!
//! `tile_etag` and `if_none_match_matches` are ported, with minor renaming,
//! from the wasm-free half of `src/tiles.rs` in
//! <https://github.com/source-cooperative/data.source.coop> (pull request #228
//! by this project's owner; Apache-2.0).

use http::{HeaderName, HeaderValue, Response, StatusCode};

/// Strong `ETag` for a response body: the leading 128 bits of its SHA-256,
/// quoted (contracts §4).
///
/// Content-derived rather than taken from the archive, so two archive
/// versions that happen to carry identical bytes for a tile share an ETag,
/// and a client holding either one revalidates to a `304`.
pub fn tile_etag(bytes: &[u8]) -> String {
    use sha2::Digest;
    let digest = sha2::Sha256::digest(bytes);
    let mut etag = String::with_capacity(34);
    etag.push('"');
    for b in &digest[..16] {
        etag.push_str(&format!("{b:02x}"));
    }
    etag.push('"');
    etag
}

/// Whether an `If-None-Match` header value matches `etag` under RFC 9110
/// §13.1.2 weak comparison: a `W/` prefix on either side is ignored, `*`
/// matches any current representation, and the header may list several tags.
pub fn if_none_match_matches(header: &str, etag: &str) -> bool {
    fn bare(tag: &str) -> &str {
        let tag = tag.trim();
        tag.strip_prefix("W/").unwrap_or(tag)
    }
    let wanted = bare(etag);
    header
        .split(',')
        .map(bare)
        .any(|candidate| candidate == "*" || candidate == wanted)
}

/// Mutable cache policy (`/vector/*`, contracts §4).
pub const MUTABLE_CACHE_CONTROL: &str =
    "public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800";

/// Immutable cache policy (`/basemaps/tiles/*`, contracts §4).
pub const IMMUTABLE_CACHE_CONTROL: &str = "public, max-age=31536000, immutable";

/// Cache policy for a 404 (unknown key, bad coordinates, or extension not
/// matching the archive's tile type).
pub const NOT_FOUND_CACHE_CONTROL: &str = "public, max-age=300";

/// Cache policy for a versioned-route 404 (issue #18): the path's `v` does
/// not match the manifest's current token for that tileset, or names a
/// tileset the versioned-route check could not resolve. Short-lived rather
/// than [`NOT_FOUND_CACHE_CONTROL`]'s five minutes, since a stale `v` is
/// expected to become current again soon after a re-sync (contracts §2).
pub const VERSION_MISMATCH_CACHE_CONTROL: &str = "public, max-age=60";

/// Which cache policy applies to a request, decided by its route.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CachePolicy {
    Mutable,
    Immutable,
}

impl CachePolicy {
    pub fn header_value(self) -> &'static str {
        match self {
            Self::Mutable => MUTABLE_CACHE_CONTROL,
            Self::Immutable => IMMUTABLE_CACHE_CONTROL,
        }
    }
}

fn header(name: &'static str, value: &str) -> (HeaderName, HeaderValue) {
    (
        HeaderName::from_static(name),
        HeaderValue::from_str(value).unwrap_or_else(|_| HeaderValue::from_static("")),
    )
}

/// `Access-Control-Expose-Headers` value (contracts §4): every header a
/// browser script may read off a cross-origin response.
pub const EXPOSE_HEADERS: &str =
    "ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region";

/// Apply the headers every response carries (contracts §4), plus
/// `X-Portolan-Build` when a manifest is currently loaded and
/// `X-Portolan-Gateway-Region` when this process reports a region.
pub fn apply_common_headers(
    resp: &mut Response<Vec<u8>>,
    manifest_generated: Option<&str>,
    gateway_region: Option<&str>,
) {
    let headers = resp.headers_mut();
    let (n, v) = header("access-control-allow-origin", "*");
    headers.insert(n, v);
    let (n, v) = header("access-control-expose-headers", EXPOSE_HEADERS);
    headers.insert(n, v);
    let (n, v) = header("timing-allow-origin", "*");
    headers.insert(n, v);
    let (n, v) = header("x-content-type-options", "nosniff");
    headers.insert(n, v);
    if let Some(generated) = manifest_generated {
        let (n, v) = header("x-portolan-build", generated);
        headers.insert(n, v);
    }
    if let Some(region) = gateway_region {
        let (n, v) = header("x-portolan-gateway-region", region);
        headers.insert(n, v);
    }
}

/// Build a short JSON error body: `{"error": "..."}`.
fn error_body(message: &str) -> Vec<u8> {
    serde_json::json!({ "error": message })
        .to_string()
        .into_bytes()
}

/// A short JSON error response with the given status, cache policy, and
/// message.
pub fn error_response(
    status: StatusCode,
    cache_control: &str,
    message: &str,
    manifest_generated: Option<&str>,
    gateway_region: Option<&str>,
) -> Response<Vec<u8>> {
    let body = error_body(message);
    let mut resp = Response::builder()
        .status(status)
        .header(http::header::CONTENT_TYPE, "application/json")
        .header(http::header::CONTENT_LENGTH, body.len())
        .header(http::header::CACHE_CONTROL, cache_control)
        .body(body)
        .expect("a static header set is always valid");
    apply_common_headers(&mut resp, manifest_generated, gateway_region);
    resp
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn etag_is_a_quoted_content_hash() {
        let a = tile_etag(b"tile bytes");
        assert_eq!(a.len(), 34, "{a}");
        assert!(a.starts_with('"') && a.ends_with('"'));
        assert_eq!(a, tile_etag(b"tile bytes"), "deterministic");
        assert_ne!(a, tile_etag(b"other bytes"));
    }

    /// Pinned against an independently precomputed SHA-256, not just
    /// against another call to `tile_etag` itself — proves the function
    /// actually implements "leading 128 bits of SHA-256, hex, quoted"
    /// rather than some other stable-but-wrong hash.
    #[test]
    fn etag_matches_a_precomputed_sha256_prefix() {
        // `python3 -c "import hashlib; print(hashlib.sha256(b'tile bytes').digest()[:16].hex())"`
        let expected = "\"64317aee63519f55efc882b8fa765735\"";
        assert_eq!(tile_etag(b"tile bytes"), expected);
    }

    #[test]
    fn if_none_match_uses_weak_comparison() {
        let etag = "\"abc\"";
        assert!(if_none_match_matches("\"abc\"", etag));
        assert!(if_none_match_matches("W/\"abc\"", etag));
        assert!(if_none_match_matches("\"zzz\", \"abc\"", etag));
        assert!(if_none_match_matches("  \"abc\"  ", etag));
        assert!(if_none_match_matches("*", etag));
        assert!(!if_none_match_matches("\"abd\"", etag));
        assert!(!if_none_match_matches("", etag));
        assert!(if_none_match_matches("\"abc\"", "W/\"abc\""));
    }
}
