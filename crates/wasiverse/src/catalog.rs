#![forbid(unsafe_code)]
//! A catalog of the caller's own: the programs, versions, and pinned files a `Wasiverse` reads
//! in place of the built-in catalog. What it holds is read by wasiverse alone.

use std::path::Path;

use wasiverse_catalog::CatalogManifest;

use crate::Error;
use crate::error::StoreError;

/// A catalog read from TOML, in the shape of the built-in one and checked as it is.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Catalog(CatalogManifest);

impl Catalog {
    /// The catalog `text` writes, checked as the built-in one is.
    pub fn from_toml_str(text: &str) -> Result<Self, Error> {
        CatalogManifest::from_toml_str(text)
            .map(Self)
            .map_err(|e| Error::Store(StoreError(wasiverse_store::Error::Catalog(e))))
    }

    /// The catalog built into the crate, which a `Wasiverse` reads when it is given none.
    pub fn built_in() -> Result<Self, Error> {
        CatalogManifest::embedded()
            .map(Self)
            .map_err(|e| Error::Store(StoreError(wasiverse_store::Error::Catalog(e))))
    }

    /// The release of each program that names none of its own, such as `wasiverse-v0.1.0`.
    pub fn release_tag(&self) -> &str {
        &self.0.release_tag
    }

    /// The catalog in the file at `path`.
    pub fn from_file(path: impl AsRef<Path>) -> Result<Self, Error> {
        Self::from_toml_str(&wasiverse_core::platform::read_file_text(path.as_ref())?)
    }

    pub(crate) fn from_manifest(manifest: CatalogManifest) -> Self {
        Self(manifest)
    }

    pub(crate) fn into_manifest(self) -> CatalogManifest {
        self.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_catalog_that_does_not_parse_names_the_catalogs_own_error() {
        let err = Catalog::from_toml_str("schema_version = [").unwrap_err();
        let Error::Store(store) = &err else {
            panic!("{err:?}");
        };
        let source = std::error::Error::source(store).expect("the catalog's error");
        assert!(source.is::<wasiverse_catalog::Error>(), "{source:?}");
        let shown = format!("{store:?}");
        assert!(shown.contains("StoreError(Catalog(Parse("), "{shown}");
        assert!(!shown.contains("Manifest"), "{shown}");
        assert!(
            err.to_string()
                .contains("catalog error: failed to parse the catalog's TOML"),
            "{err}"
        );
    }
}
