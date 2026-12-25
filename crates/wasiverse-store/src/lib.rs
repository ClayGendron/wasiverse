#![forbid(unsafe_code)]
//! The store of wasiverse's programs: the catalog of programs and their pins, the folder their
//! files are kept in, downloading those files, and checking each against its pin.
//!
//! This is the one crate of wasiverse that opens a network connection, and only with its
//! `download` feature. The engine, which runs a program, links no network client.
//!
//! This crate is a part of `wasiverse`. It is published only because `wasiverse` depends on it,
//! and it may change in any release. Depend on `wasiverse` instead.

#[cfg(unix)]
mod checked;
#[cfg(feature = "download")]
pub mod download;
pub mod store;

pub use store::{ArtifactStore, DownloadedFile, PrecompiledCache};
#[doc(hidden)]
pub use store::{read_again, read_as_checked, whole_reads};
pub use wasiverse_catalog::*;

/// Why the store could not find, fetch or check a program's files.
#[derive(Debug, thiserror::Error)]
#[non_exhaustive]
pub enum Error {
    /// A file is missing or does not match its pin.
    #[error("program download or verification failed: {0}")]
    Artifact(String),
    /// A file could not be fetched: its source could not be reached or read, its address was
    /// refused, or it could not be written where it goes. The words name no credential or query
    /// of the address.
    #[error("download failed: {0}")]
    Download(String),
    /// A precompiled module was refused by the cache it was to be installed in.
    #[error("unverified compiled program refused: {0}")]
    Precompiled(String),
    /// The catalog could not be read, or a file could not be hashed.
    #[error("catalog error: {0}")]
    Catalog(#[from] wasiverse_catalog::Error),
    /// Reading or writing the store's folder failed.
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),
}
