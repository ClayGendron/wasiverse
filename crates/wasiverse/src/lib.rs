#![forbid(unsafe_code)]
//! The `wasiverse` crate: the `wasiverse` command (built with the default `cli` feature) and a
//! library that downloads catalog programs and runs them by name in a sandbox.
//!
//! [`Wasiverse`] is where every call starts: [`Wasiverse::download`] fetches a program once and checks it
//! against its pin, [`Wasiverse::run`] runs it and never downloads, and
//! [`Wasiverse::open_session`] keeps one alive across turns, to snapshot and start again from.
//!
//! A run answers the program from the callbacks its options hold. [`Wasiverse::start`] hands
//! back the run instead, to step by hand: each [`Event`] it returns is answered with an
//! [`Answer`], on any thread.
//!
//! ```toml
//! [dependencies]
//! wasiverse = { version = "0.1", default-features = false, features = ["cranelift", "download"] }
//! ```

mod catalog;
mod drive;
mod endings;
mod error;
mod front_door;
#[doc(hidden)]
pub mod internal;
mod listing;
mod lower;
mod options;
mod private_root;
mod program;
pub mod results;
mod session;
mod snapshot;
mod store;
pub mod tools;

pub use catalog::Catalog;
pub use drive::{Answer, Event, Next, Run};
pub use endings::{SessionEnd, ShutdownOutcome, StopReason};
pub use error::{
    EngineError, EngineErrorKind, Error, Feature, SnapshotOutput, SnapshotUse, StoreError,
};
// The fields of two errors, which the command and the bindings read; not a promise.
#[doc(hidden)]
pub use error::{KnownNames, PrepareStep};
pub use front_door::{
    Cache, Completed, DownloadFrom, SnapshotFrom, Stats, Wasiverse, WasiverseOptions,
};
pub use listing::Package;
pub use options::{
    CancelHandle, Determinism, Entrypoint, Grant, HandleFileProvider, Mount, MountSource,
    OnHostCall, OnOutput, OutputChunk, OutputKeep, OutputStream, Root, RunOptions, SessionOptions,
    TurnOptions,
};
pub use program::Program;
pub use session::Session;
pub use snapshot::{DownloadedFile, Snapshot, SnapshotOrigin};
pub use tools::{Gate, Tool, ToolCall, ToolOutcome, ToolRecord};
pub use wasiverse_wasi_p1::{
    Errno, FileFault, FileRecord, FsError, FsReply, FsRequest, RefusedAt, RefusedCause,
    RefusedWrite,
};
// The parts of a file request and of its reply, which a `HandleFileProvider` reads and writes.
pub use wasiverse_wasi_p1::{
    AccessMode, DirEntry, DirPage, FdFlags, FileStat, FileType, OpenFlags, OpenedHandle, TimeSpec,
    WriteTarget,
};

/// A run's file record is read, never written, by a caller: wasiverse alone records into it.
///
/// ```compile_fail,E0624
/// let mut record = wasiverse::FileRecord::default();
/// record.record_call("open");
/// ```
///
/// ```compile_fail,E0624
/// let mut record = wasiverse::FileRecord::default();
/// record.record_fault("open", "/data/a.txt", "the disk is gone");
/// ```
///
/// ```compile_fail,E0624
/// let mut record = wasiverse::FileRecord::default();
/// record.record_refused(
///     "/data",
///     "write",
///     vec![],
///     wasiverse::Errno::Rofs,
///     wasiverse::RefusedAt::Call,
///     wasiverse::RefusedCause::ReadOnly,
/// );
/// ```
///
/// ```
/// let record = wasiverse::FileRecord::default();
/// assert!(record.calls.is_empty() && record.faults.is_empty() && record.refused.is_empty());
/// ```
#[cfg(doctest)]
struct ARecordIsReadOnly;

/// The engine's compile cache, as a download installs into it, is the crate's own: no caller
/// can hand it to a download.
///
/// ```compile_fail,E0425
/// let _ = wasiverse::internal::EngineCache;
/// ```
///
/// ```compile_fail,E0425
/// let _ = wasiverse::internal::precompiled_cache;
/// ```
#[cfg(doctest)]
struct TheEngineCacheIsTheCratesOwn;
