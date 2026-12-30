#![forbid(unsafe_code)]
//! A program's memory kept to start from again ([`Snapshot`]), where it came from
//! ([`SnapshotOrigin`]), and a file a download checked ([`DownloadedFile`]). Each is the crate's
//! own type, so the engine below may change its own without changing what a caller reads.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use wasiverse_core::snapshot_memory::SnapshotMemory;

use crate::error::Error;

/// Where a snapshot came from: the program and the exact files that made it, and what its maker
/// was given. A start from the snapshot is refused unless the program, its binary, and its
/// library are the same.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct SnapshotOrigin {
    /// The catalog name of the program that made the snapshot.
    pub program: String,
    /// The code run to make it, or empty for a snapshot of a session.
    pub code: String,
    /// The SHA-256 of `code`.
    pub code_sha256: String,
    /// The fuel `code` was given, if any.
    pub code_fuel_used: Option<u64>,
    /// The memory's size: a whole number of 64 KiB pages.
    pub memory_bytes: usize,
    /// The SHA-256 of the memory, which [`crate::Completed::snapshot_memory_sha256`] repeats.
    pub memory_sha256: String,
    /// The home folder of the program that made it.
    pub home: String,
    /// The paths in the sandbox of the making's root, grants and mounts.
    pub sandbox_paths: Vec<String>,
    /// The names of the environment variables it was made with.
    pub env_names: Vec<String>,
    /// The SHA-256 of the module whose memory it is.
    pub wasm_sha256: String,
    /// The SHA-256 of the program's library file, or empty for a program that has none.
    pub library_sha256: String,
    /// The version of the engine that made it.
    pub wasiverse_version: String,
    /// When it was made.
    pub made_at: String,
    /// `session` for a session's memory between two turns, `code` for code run once.
    pub made_from: String,
    /// For a snapshot of a session, the `memory_sha256` of the snapshot its session started from.
    pub parent_memory_sha256: Option<String>,
}

impl SnapshotOrigin {
    /// The engine's origin, as this crate names it.
    fn of(o: &wasiverse_core::snapshot::SnapshotOrigin) -> Self {
        Self {
            program: o.program.clone(),
            code: o.code.clone(),
            code_sha256: o.code_sha256.clone(),
            code_fuel_used: o.code_fuel_used,
            memory_bytes: o.memory_bytes,
            memory_sha256: o.memory_sha256.clone(),
            home: o.home.clone(),
            sandbox_paths: o.sandbox_paths.clone(),
            env_names: o.env_names.clone(),
            wasm_sha256: o.wasm_sha256.clone(),
            library_sha256: o.library_sha256.clone(),
            wasiverse_version: o.wasiverse_version.clone(),
            made_at: o.made_at.clone(),
            made_from: o.made_from.clone(),
            parent_memory_sha256: o.parent_memory_sha256.clone(),
        }
    }
}

/// A program's memory, kept to start a session or a run of the same program from, with where it
/// came from. It is checked when it is made and when it is loaded. A clone shares its memory.
#[derive(Debug, Clone)]
pub struct Snapshot {
    engine: wasiverse_core::snapshot::Snapshot,
    origin: Arc<SnapshotOrigin>,
}

impl Snapshot {
    pub(crate) fn of(engine: wasiverse_core::snapshot::Snapshot) -> Self {
        let origin = Arc::new(SnapshotOrigin::of(engine.origin()));
        Self { engine, origin }
    }

    /// This snapshot, recorded as made by running `code` once.
    pub(crate) fn made_from_code(self, code: &str) -> Self {
        Self::of(self.engine.made_from_code(code))
    }

    /// Where the snapshot came from.
    pub fn origin(&self) -> &SnapshotOrigin {
        &self.origin
    }

    /// The program's linear memory when the snapshot was taken.
    pub fn memory(&self) -> &[u8] {
        self.engine.image()
    }

    /// The memory itself, for a start to use with no copy of its own.
    pub(crate) fn shared_memory(&self) -> Arc<SnapshotMemory> {
        self.engine.shared_image()
    }

    /// Load a saved snapshot from `path`, checking that the file is private to its owner, that
    /// no live session may write to its folder, and its header and digest.
    pub fn load(path: &Path) -> Result<Self, Error> {
        Self::load_with_max_bytes(path, None)
    }

    /// Load a saved snapshot as [`Snapshot::load`] does, refusing one whose memory would be
    /// larger than `max_bytes` before any of it is read.
    pub fn load_with_max_bytes(path: &Path, max_bytes: Option<usize>) -> Result<Self, Error> {
        let engine = wasiverse_core::snapshot::Snapshot::load_with_max_bytes(path, max_bytes)
            .map_err(Error::from_core)?;
        Ok(Self::of(engine))
    }

    /// Save the snapshot to `path` with owner-only permissions, replacing any file there in one
    /// step. A folder a live session may write to is refused.
    pub fn save(&self, path: &Path) -> Result<(), Error> {
        self.engine.save(path).map_err(Error::from_core)
    }

    /// Check that the snapshot was made by `program` (a catalog name), from the binary and the
    /// library whose SHA-256 digests are given, and that its memory fits `memory_limit`. Another
    /// program's snapshot is refused by name before any digest is compared. A caller checks a
    /// snapshot with `Wasiverse::check_snapshot`, which reads the digests from the store.
    pub(crate) fn check(
        &self,
        program: &str,
        wasm_sha256: &str,
        library_sha256: &str,
        memory_limit: Option<usize>,
    ) -> Result<(), Error> {
        self.engine
            .check(program, wasm_sha256, library_sha256, memory_limit)
            .map_err(Error::from_core)
    }
}

/// A file of a program that a download fetched, or found in place, and checked against its pin.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct DownloadedFile {
    /// The catalog name of the program the file belongs to.
    pub program: String,
    /// What the file is to the program, as the catalog names it.
    pub role: String,
    /// Where the file is in the store.
    pub path: PathBuf,
    /// The file's SHA-256, which matched its pin.
    pub sha256: String,
    /// The file's size.
    pub size_bytes: u64,
}

#[cfg(feature = "download")]
impl DownloadedFile {
    /// The store's record of a file, as this crate names it.
    pub(crate) fn of(f: wasiverse_store::DownloadedFile) -> Self {
        Self {
            program: f.program,
            role: f.role,
            path: f.path,
            sha256: f.sha256,
            size_bytes: f.size_bytes,
        }
    }
}
