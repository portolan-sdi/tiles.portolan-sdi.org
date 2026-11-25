//! Reading one archive safely (contracts §4 size limits):
//!
//! - any single upstream read is refused above [`MAX_UPSTREAM_READ_BYTES`]
//!   (8 MiB), refused *before* the HTTP request is made — a hostile
//!   directory entry claiming a huge `length` must not even reach the
//!   network, let alone an allocation;
//! - a decompressed tile above [`MAX_DECOMPRESSED_TILE_BYTES`] (4 MiB) is
//!   refused, with decompression stopping as soon as that much output has
//!   been produced rather than after running an unbounded `read_to_end`
//!   (pmtiles' own `Compression::decompress` is exactly that: unbounded, and
//!   not part of its public API to override);
//! - the archive's actual header is checked against the manifest's `v`
//!   (content hash) and `t` (tile type) once read, so a manifest gone stale
//!   relative to what's actually at `u` right now is a `503`, not a
//!   mislabeled `200`.
//!
//! A 256 MB Lambda makes the first two load-bearing: nothing here may give a
//! hostile or merely corrupt archive room to exhaust it.

use std::io::Read;
use std::sync::{Arc, Mutex};

use bytes::Bytes;
use pmtiles::{AsyncBackend, BackendResponse, Compression, PmtError, PmtResult};

/// Any single upstream read above this size is refused before it is made.
pub const MAX_UPSTREAM_READ_BYTES: usize = 8 * 1024 * 1024;

/// A decompressed tile above this size is refused.
pub const MAX_DECOMPRESSED_TILE_BYTES: usize = 4 * 1024 * 1024;

/// Wraps any [`AsyncBackend`], capping every read at [`MAX_UPSTREAM_READ_BYTES`]
/// and capturing the bytes of the first read at offset 0 (the archive's
/// header) for [`header_hash`] to check against the manifest's `v`.
pub struct LimitedBackend<B> {
    inner: B,
    max_read: usize,
    captured_header: Arc<Mutex<Option<Bytes>>>,
}

impl<B> LimitedBackend<B> {
    pub fn new(inner: B, max_read: usize, captured_header: Arc<Mutex<Option<Bytes>>>) -> Self {
        Self {
            inner,
            max_read,
            captured_header,
        }
    }
}

impl<B: AsyncBackend + Sync + Send> AsyncBackend for LimitedBackend<B> {
    async fn read(&self, offset: u64, length: usize) -> PmtResult<BackendResponse> {
        if length > self.max_read {
            return Err(PmtError::Reading(std::io::Error::other(format!(
                "upstream read of {length} bytes at offset {offset} exceeds the {} byte limit",
                self.max_read
            ))));
        }
        let response = self.inner.read(offset, length).await?;
        if offset == 0 {
            let mut guard = self
                .captured_header
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            if guard.is_none() {
                *guard = Some(response.bytes.clone());
            }
        }
        Ok(response)
    }
}

/// The archive's version token (contracts §3): the first 12 hex characters
/// of a SHA-256 over bytes 0-126 of the archive (its fixed header).
///
/// `None` if `header` is shorter than the 127-byte header itself — too short
/// to be a valid v3 archive, which is caught separately when pmtiles parses
/// it.
pub fn header_hash(header: &[u8]) -> Option<String> {
    if header.len() < 127 {
        return None;
    }
    use sha2::Digest;
    let digest = sha2::Sha256::digest(&header[..127]);
    let mut s = String::with_capacity(12);
    for b in &digest[..6] {
        s.push_str(&format!("{b:02x}"));
    }
    Some(s)
}

/// Why `decompress_bounded` refused to produce a result.
#[derive(Debug, PartialEq, Eq)]
pub enum DecompressError {
    /// Decompressing would produce (or already produced) more than the
    /// limit.
    TooLarge,
    /// A compression this build cannot decompress (also pmtiles' own
    /// `Compression::Unknown`), or a decoder error partway through.
    Failed,
}

/// Decompress `bytes`, compressed as `compression`, stopping as soon as the
/// output would exceed `limit` rather than decompressing to completion
/// first and checking afterward — the difference that matters against a
/// compression bomb.
pub fn decompress_bounded(
    compression: Compression,
    bytes: &[u8],
    limit: usize,
) -> Result<Vec<u8>, DecompressError> {
    match compression {
        Compression::None => {
            if bytes.len() > limit {
                return Err(DecompressError::TooLarge);
            }
            Ok(bytes.to_vec())
        }
        Compression::Gzip => read_bounded(flate2::read::GzDecoder::new(bytes), limit),
        Compression::Brotli => read_bounded(brotli::Decompressor::new(bytes, 4096), limit),
        Compression::Zstd => {
            let decoder =
                zstd::stream::read::Decoder::new(bytes).map_err(|_| DecompressError::Failed)?;
            read_bounded(decoder, limit)
        }
        Compression::Unknown => Err(DecompressError::Failed),
    }
}

/// Read all of `r`, in small chunks, refusing as soon as `limit` is passed.
fn read_bounded(mut r: impl Read, limit: usize) -> Result<Vec<u8>, DecompressError> {
    const CHUNK: usize = 64 * 1024;
    let mut out = Vec::with_capacity(CHUNK.min(limit.saturating_add(1)));
    let mut buf = [0u8; CHUNK];
    loop {
        let n = r.read(&mut buf).map_err(|_| DecompressError::Failed)?;
        if n == 0 {
            break;
        }
        out.extend_from_slice(&buf[..n]);
        if out.len() > limit {
            return Err(DecompressError::TooLarge);
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A trivial in-memory `AsyncBackend` for exercising `LimitedBackend`
    /// without a real archive or network.
    struct FixedBackend(Bytes);

    impl AsyncBackend for FixedBackend {
        async fn read(&self, offset: u64, length: usize) -> PmtResult<BackendResponse> {
            let start = offset as usize;
            let end = (start + length).min(self.0.len());
            Ok(BackendResponse::new(self.0.slice(start..end)))
        }
    }

    #[tokio::test]
    async fn reads_within_the_limit_pass_through() {
        let backend = LimitedBackend::new(
            FixedBackend(Bytes::from_static(b"hello world")),
            1024,
            Arc::new(Mutex::new(None)),
        );
        let resp = backend.read(0, 5).await.unwrap();
        assert_eq!(&resp.bytes[..], b"hello");
    }

    #[tokio::test]
    async fn a_read_longer_than_the_limit_is_refused_before_the_inner_read() {
        let backend = LimitedBackend::new(
            FixedBackend(Bytes::from_static(b"hello world")),
            4,
            Arc::new(Mutex::new(None)),
        );
        let result = backend.read(0, 5).await;
        assert!(
            result.is_err(),
            "a 5-byte read must be refused by a 4-byte limit"
        );
    }

    #[tokio::test]
    async fn the_first_read_at_offset_zero_is_captured() {
        let captured = Arc::new(Mutex::new(None));
        let backend = LimitedBackend::new(
            FixedBackend(Bytes::from_static(b"0123456789")),
            1024,
            captured.clone(),
        );
        backend.read(0, 5).await.unwrap();
        assert_eq!(captured.lock().unwrap().as_deref(), Some(&b"01234"[..]));
        // A later, non-zero-offset read must not overwrite it.
        backend.read(3, 2).await.unwrap();
        assert_eq!(captured.lock().unwrap().as_deref(), Some(&b"01234"[..]));
    }

    #[test]
    fn header_hash_matches_a_precomputed_sha256_prefix() {
        let header = vec![0u8; 127];
        let expected = {
            use sha2::Digest;
            let digest = sha2::Sha256::digest(&header);
            digest[..6]
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect::<String>()
        };
        assert_eq!(header_hash(&header), Some(expected));
    }

    #[test]
    fn header_hash_is_none_for_a_short_header() {
        assert_eq!(header_hash(&[0u8; 50]), None);
    }

    #[test]
    fn decompresses_gzip_within_the_limit() {
        let plain = b"a decompressed tile, well under the limit";
        let mut gz = flate2::read::GzEncoder::new(&plain[..], flate2::Compression::default());
        let mut compressed = Vec::new();
        gz.read_to_end(&mut compressed).unwrap();
        let result = decompress_bounded(Compression::Gzip, &compressed, 1024).unwrap();
        assert_eq!(result, plain);
    }

    #[test]
    fn refuses_gzip_decompressing_past_the_limit() {
        let plain = vec![b'x'; 10_000];
        let mut gz = flate2::read::GzEncoder::new(&plain[..], flate2::Compression::default());
        let mut compressed = Vec::new();
        gz.read_to_end(&mut compressed).unwrap();
        let result = decompress_bounded(Compression::Gzip, &compressed, 100);
        assert_eq!(result, Err(DecompressError::TooLarge));
    }

    #[test]
    fn none_compression_is_bytes_as_is_within_the_limit() {
        let result = decompress_bounded(Compression::None, b"raw bytes", 1024).unwrap();
        assert_eq!(result, b"raw bytes");
    }

    #[test]
    fn none_compression_past_the_limit_is_refused() {
        let result = decompress_bounded(Compression::None, b"raw bytes", 3);
        assert_eq!(result, Err(DecompressError::TooLarge));
    }

    #[test]
    fn unknown_compression_is_refused() {
        let result = decompress_bounded(Compression::Unknown, b"anything", 1024);
        assert_eq!(result, Err(DecompressError::Failed));
    }
}
