//! Tile route parsing (contracts §2).
//!
//! The URL-parsing ideas here — parsing from the right, rejecting non-canonical
//! coordinate spellings so one tile has exactly one URL — are ported from the
//! wasm-free half of `src/tiles.rs` in
//! <https://github.com/source-cooperative/data.source.coop> (pull request #228
//! by this project's owner; Apache-2.0). The archive-suffix-based key scheme
//! that PR used (`…/{archive}.pmtiles/{z}/{x}/{y}.{ext}`) does not apply here —
//! this gateway's routes are `/vector/{key}/…` and `/basemaps/tiles/{key}/…`
//! against a manifest (contracts §2–3) rather than an object-store key — so the
//! route prefixes and manifest lookup below are specific to this service.

/// Which manifest section a route reads from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Namespace {
    Vector,
    Basemaps,
}

/// The tile kinds this gateway knows how to serve, and the URL extensions that
/// name them.
///
/// This is the single mapping between a manifest `t` value, a URL extension,
/// and a [`pmtiles::TileType`] used to call the archive reader — so "manifest
/// says `mvt`, URL says `.png`" and "manifest says a type this gateway cannot
/// serve" are both representable only as a declined match, never as a
/// mislabeled response.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TileKind {
    Mvt,
    Png,
    Jpg,
    Webp,
    Avif,
}

impl TileKind {
    /// Parse a URL extension. `.pbf` is accepted as a synonym for `.mvt`, and
    /// `.jpeg` for `.jpg` — both spellings occur in the wild.
    pub fn from_ext(ext: &str) -> Option<Self> {
        Some(match ext {
            "mvt" | "pbf" => Self::Mvt,
            "png" => Self::Png,
            "jpg" | "jpeg" => Self::Jpg,
            "webp" => Self::Webp,
            "avif" => Self::Avif,
            _ => return None,
        })
    }

    /// Parse a manifest `t` value (contracts §3: `"mvt"`, `"png"`, `"jpg"`,
    /// `"webp"`, `"avif"`).
    pub fn from_manifest_t(t: &str) -> Option<Self> {
        Some(match t {
            "mvt" => Self::Mvt,
            "png" => Self::Png,
            "jpg" => Self::Jpg,
            "webp" => Self::Webp,
            "avif" => Self::Avif,
            _ => return None,
        })
    }

    /// `Content-Type` for a tile of this kind (contracts §4).
    pub fn content_type(self) -> &'static str {
        match self {
            Self::Mvt => "application/vnd.mapbox-vector-tile",
            Self::Png => "image/png",
            Self::Jpg => "image/jpeg",
            Self::Webp => "image/webp",
            Self::Avif => "image/avif",
        }
    }

    /// The [`pmtiles::TileType`] this kind reads from an archive.
    pub fn to_pmtiles_type(self) -> pmtiles::TileType {
        match self {
            Self::Mvt => pmtiles::TileType::Mvt,
            Self::Png => pmtiles::TileType::Png,
            Self::Jpg => pmtiles::TileType::Jpeg,
            Self::Webp => pmtiles::TileType::Webp,
            Self::Avif => pmtiles::TileType::Avif,
        }
    }
}

/// A parsed `/vector/{key}/{z}/{x}/{y}.{ext}` or
/// `/basemaps/tiles/{key}/{z}/{x}/{y}.{ext}` request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TileRequest<'a> {
    pub namespace: Namespace,
    /// The lookup key under the *unversioned* interpretation: everything
    /// between the route prefix and the trailing `{z}/{x}/{y}.{ext}`. May
    /// itself contain `/` and `:`. Still populated even when
    /// [`version_candidate`](Self::version_candidate) is `Some`, so a caller
    /// can fall back to it (contracts §2's disambiguation rule).
    pub key: &'a str,
    pub z: u8,
    pub x: u32,
    pub y: u32,
    pub ext: TileKind,
    /// Issue #18's versioned route (`/vector/{id}/{v}/{z}/{x}/{y}.{ext}`),
    /// `Namespace::Vector` only (basemap routes already encode `<set>/<build>`
    /// in their key and are out of scope). `Some((id, v))` when the segment
    /// immediately before `{z}/{x}/{y}.{ext}` has the version-token shape
    /// ([`is_version_token_shape`]) and a non-empty tileset id remains
    /// before it.
    ///
    /// This is a *candidate*, not a confirmation: the id segment of a live
    /// tileset could in principle itself be 12 lowercase hex characters, so
    /// the caller must still check this `id` against the manifest and fall
    /// back to [`key`](Self::key) (the full, unversioned string) when it is
    /// not a known tileset -- see contracts.md §2's disambiguation rule for
    /// why that order can never misroute a tileset id that is actually
    /// live.
    pub version_candidate: Option<(&'a str, &'a str)>,
}

/// The version-token shape confirmed from the sync pipeline
/// (`sync/src/portolan_tiles_sync/pmtiles.py::version_token`, contracts §3):
/// exactly 12 lowercase hex characters (the first 12 of a SHA-256
/// hexdigest, which `hashlib`/Python's own hex encoding always lower-cases).
pub fn is_version_token_shape(s: &str) -> bool {
    s.len() == 12
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

const VECTOR_PREFIX: &str = "/vector/";
const BASEMAPS_PREFIX: &str = "/basemaps/tiles/";

/// Maximum zoom level a tile route accepts (contracts §2: `0 ≤ z ≤ 30`).
const MAX_ZOOM: u8 = 30;

/// Parse a request path into a tile route, or `None` if it is not one of
/// this gateway's two tile routes, or its coordinates are not canonical.
///
/// **Declines rather than guesses** on anything uncertain: an over-eager match
/// here would misroute a request that should have gone somewhere else (not a
/// risk for this service's single catch-the-rest router, but the discipline
/// carries over from the code this was ported from, where it mattered a great
/// deal — see the module docs).
pub fn parse(path: &str) -> Option<TileRequest<'_>> {
    let (namespace, rest) = if let Some(r) = path.strip_prefix(VECTOR_PREFIX) {
        (Namespace::Vector, r)
    } else {
        let r = path.strip_prefix(BASEMAPS_PREFIX)?;
        (Namespace::Basemaps, r)
    };

    // Parsed from the right: the last three `/`-separated segments are
    // `{z}/{x}/{y}.{ext}`; whatever remains (and is non-empty) is the key.
    let (rest, y_ext) = rest.rsplit_once('/')?;
    let (rest, x_s) = rest.rsplit_once('/')?;
    let (key, z_s) = rest.rsplit_once('/')?;
    if key.is_empty() {
        return None;
    }

    let (y_s, ext_s) = y_ext.split_once('.')?;
    let ext = TileKind::from_ext(ext_s)?;

    let z = parse_coord::<u8>(z_s)?;
    if z > MAX_ZOOM {
        return None;
    }
    let x = parse_coord::<u32>(x_s)?;
    let y = parse_coord::<u32>(y_s)?;
    let bound = 1u64 << z;
    if u64::from(x) >= bound || u64::from(y) >= bound {
        return None;
    }

    // Issue #18: a versioned vector route candidate -- see `version_candidate`'s
    // own docs for why this is only a candidate, and only for `Vector`.
    let version_candidate = if namespace == Namespace::Vector {
        key.rsplit_once('/').and_then(|(prefix, last)| {
            (!prefix.is_empty() && is_version_token_shape(last)).then_some((prefix, last))
        })
    } else {
        None
    };

    Some(TileRequest {
        namespace,
        key,
        z,
        x,
        y,
        ext,
        version_candidate,
    })
}

/// Parse a canonical decimal coordinate: digits only, no leading zeros except
/// `0` itself, no sign.
///
/// Ported from the PR this module's docs name: without this, `/05/9/12.mvt`
/// and `/5/9/12.mvt` would be accepted as two different URLs for the same
/// tile, which is both wasteful (distinct CDN cache entries for identical
/// bytes) and how an attacker inflates a cache with spellings of the same
/// resource.
fn parse_coord<T: std::str::FromStr>(s: &str) -> Option<T> {
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    if s.len() > 1 && s.starts_with('0') {
        return None;
    }
    s.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vector(path: &str) -> Option<TileRequest<'_>> {
        parse(path)
    }

    #[test]
    fn parses_a_vector_tile_url() {
        let r = vector("/vector/foo/bar/5/9/12.mvt").unwrap();
        assert_eq!(r.namespace, Namespace::Vector);
        assert_eq!(r.key, "foo/bar");
        assert_eq!((r.z, r.x, r.y), (5, 9, 12));
        assert_eq!(r.ext, TileKind::Mvt);
    }

    #[test]
    fn parses_a_basemaps_tile_url() {
        let r = parse("/basemaps/tiles/base/v1/5/9/12.pbf").unwrap();
        assert_eq!(r.namespace, Namespace::Basemaps);
        assert_eq!(r.key, "base/v1");
        assert_eq!(r.ext, TileKind::Mvt);
    }

    #[test]
    fn single_segment_key() {
        let r = vector("/vector/simple/0/0/0.mvt").unwrap();
        assert_eq!(r.key, "simple");
    }

    #[test]
    fn a_key_four_segments_deep() {
        let r = vector("/vector/a/b/c/d/5/9/12.mvt").unwrap();
        assert_eq!(r.key, "a/b/c/d");
    }

    #[test]
    fn a_key_containing_a_colon() {
        let r = vector("/vector/catalog:id/5/9/12.mvt").unwrap();
        assert_eq!(r.key, "catalog:id");
    }

    #[test]
    fn numeric_key_segments_directly_before_zxy() {
        let r = vector("/vector/catalog/123/5/9/12.mvt").unwrap();
        assert_eq!(r.key, "catalog/123");
        assert_eq!((r.z, r.x, r.y), (5, 9, 12));
    }

    #[test]
    fn extension_aliases() {
        for (ext, kind) in [
            ("mvt", TileKind::Mvt),
            ("pbf", TileKind::Mvt),
            ("png", TileKind::Png),
            ("jpg", TileKind::Jpg),
            ("jpeg", TileKind::Jpg),
            ("webp", TileKind::Webp),
            ("avif", TileKind::Avif),
        ] {
            let path = format!("/vector/a/1/0/0.{ext}");
            let r = vector(&path).unwrap();
            assert_eq!(r.ext, kind, ".{ext}");
        }
    }

    #[test]
    fn unknown_extension_is_declined() {
        assert!(vector("/vector/a/1/0/0.txt").is_none());
    }

    #[test]
    fn non_tile_routes_are_declined() {
        for path in [
            "/",
            "/index.json",
            "/styles/foo/bar.json",
            "/basemaps/base.json",
            "/vector/foo/tilejson.json",
        ] {
            assert!(parse(path).is_none(), "should decline {path:?}");
        }
    }

    #[test]
    fn missing_key_is_declined() {
        assert!(vector("/vector/5/9/12.mvt").is_none());
    }

    #[test]
    fn non_canonical_coordinates_are_declined() {
        for path in [
            "/vector/a/05/9/12.mvt",
            "/vector/a/5/09/12.mvt",
            "/vector/a/5/9/012.mvt",
            "/vector/a/+5/9/12.mvt",
            "/vector/a/-5/9/12.mvt",
            "/vector/a/5/9/-12.mvt",
            "/vector/a/5 /9/12.mvt",
            "/vector/a/5/9/1_2.mvt",
            "/vector/a//9/12.mvt",
        ] {
            assert!(parse(path).is_none(), "should decline {path:?}");
        }
    }

    #[test]
    fn zero_is_canonical() {
        assert!(vector("/vector/a/0/0/0.mvt").is_some());
    }

    #[test]
    fn zoom_above_max_is_declined() {
        assert!(vector("/vector/a/31/0/0.mvt").is_none());
        assert!(vector("/vector/a/30/0/0.mvt").is_some());
    }

    #[test]
    fn out_of_range_xy_is_declined() {
        // z=3 => 8x8 grid; x=8 is one past the edge.
        assert!(vector("/vector/a/3/8/0.mvt").is_none());
        assert!(vector("/vector/a/3/7/7.mvt").is_some());
    }

    #[test]
    fn overflowing_coordinates_are_declined() {
        assert!(vector("/vector/a/256/0/0.mvt").is_none());
        assert!(vector("/vector/a/5/4294967296/0.mvt").is_none());
    }

    #[test]
    fn content_types_match_contracts() {
        assert_eq!(
            TileKind::Mvt.content_type(),
            "application/vnd.mapbox-vector-tile"
        );
        assert_eq!(TileKind::Png.content_type(), "image/png");
        assert_eq!(TileKind::Jpg.content_type(), "image/jpeg");
        assert_eq!(TileKind::Webp.content_type(), "image/webp");
        assert_eq!(TileKind::Avif.content_type(), "image/avif");
    }

    #[test]
    fn manifest_t_values_round_trip() {
        for (t, kind) in [
            ("mvt", TileKind::Mvt),
            ("png", TileKind::Png),
            ("jpg", TileKind::Jpg),
            ("webp", TileKind::Webp),
            ("avif", TileKind::Avif),
        ] {
            assert_eq!(TileKind::from_manifest_t(t), Some(kind));
        }
        assert_eq!(TileKind::from_manifest_t("jpeg"), None);
        assert_eq!(TileKind::from_manifest_t("bogus"), None);
    }

    // -- Issue #18: versioned tile paths --------------------------------

    #[test]
    fn version_token_shape_matches_the_sync_pipeline() {
        // sync/src/portolan_tiles_sync/pmtiles.py::version_token: the first
        // 12 lowercase hex characters of a SHA-256 hexdigest.
        assert!(is_version_token_shape("9c1b4f0a72de"));
        assert!(is_version_token_shape("000000000000"));
        assert!(
            !is_version_token_shape("9c1b4f0a72d"),
            "11 chars, too short"
        );
        assert!(
            !is_version_token_shape("9c1b4f0a72de0"),
            "13 chars, too long"
        );
        assert!(
            !is_version_token_shape("9C1B4F0A72DE"),
            "uppercase is never produced"
        );
        assert!(!is_version_token_shape("9c1b4f0a72dg"), "g is not hex");
        assert!(!is_version_token_shape(""), "empty");
    }

    #[test]
    fn a_versioned_vector_url_yields_a_version_candidate() {
        let r = vector("/vector/cat/coll/9c1b4f0a72de/5/9/12.mvt").unwrap();
        assert_eq!(
            r.key, "cat/coll/9c1b4f0a72de",
            "the full, unversioned key stays available for fallback"
        );
        assert_eq!(r.version_candidate, Some(("cat/coll", "9c1b4f0a72de")));
    }

    #[test]
    fn an_unversioned_vector_url_has_no_version_candidate() {
        let r = vector("/vector/cat/coll/5/9/12.mvt").unwrap();
        assert_eq!(r.key, "cat/coll");
        assert_eq!(r.version_candidate, None);
    }

    #[test]
    fn a_wrong_shape_segment_before_zxy_is_not_a_version_candidate() {
        for key in [
            "cat/9c1b4f0a72d",      // 11 chars
            "cat/9c1b4f0a72de0",    // 13 chars
            "cat/9C1B4F0A72DE",     // uppercase
            "cat/bergingsgebieden", // an ordinary collection name
        ] {
            let path = format!("/vector/{key}/5/9/12.mvt");
            let r = vector(&path).unwrap();
            assert_eq!(r.version_candidate, None, "{path:?}");
        }
    }

    #[test]
    fn a_bare_version_shaped_single_segment_key_is_not_a_version_candidate() {
        // No tileset id precedes it, so there is nothing to strip the
        // version off of -- must fall through to the unversioned parse.
        let r = vector("/vector/9c1b4f0a72de/5/9/12.mvt").unwrap();
        assert_eq!(r.key, "9c1b4f0a72de");
        assert_eq!(r.version_candidate, None);
    }

    #[test]
    fn basemaps_never_compute_a_version_candidate() {
        // Basemap routes already encode `<set>/<build>` in the key and are
        // out of scope for issue #18.
        let r = parse("/basemaps/tiles/base/9c1b4f0a72de/5/9/12.pbf").unwrap();
        assert_eq!(r.namespace, Namespace::Basemaps);
        assert_eq!(r.version_candidate, None);
    }
}
