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
//! The types of a file request and of its reply, such as [`FsRequest`], [`FileStat`], and
//! [`DirPage`], come from the crate's file layer and are this crate's API: they change only as
//! the rest of it does. A provider builds its answers with their constructors, and a test of a
//! provider builds the requests it hands it with theirs, such as [`FsRequest::open`]. A `match`
//! on a request or its parts ends with an arm for the rest. An arm that names a request's fields
//! ends with `..`, since a request can gain a field.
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
mod late_archive;
mod listing;
mod lower;
mod options;
mod private_root;
mod program;
mod read_ahead;
pub mod results;
mod session;
mod snapshot;
mod store;
pub mod tools;

pub use catalog::Catalog;
pub use drive::{Answer, Event, Next, Run};
pub use endings::{SessionEnd, ShutdownOutcome, StopReason};
pub use error::{
    EngineError, EngineErrorKind, Error, Feature, KnownNames, PrepareStep, SnapshotOutput,
    SnapshotUse, StoreError,
};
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
    RefusedWrite, UnknownWord,
};
// The parts of a file request and of its reply, which a `HandleFileProvider` reads and writes.
// Each is this crate's promise as much as a type defined here.
// The two numbers a request names a mount and an open file by are re-exported by name, so a
// provider holds them as the crate's types and not as the integers they are today.
pub use wasiverse_wasi_p1::{
    AccessMode, DirEntry, DirPage, FdFlags, FileStat, FileType, FsHandle, MountId, OpenFlags,
    OpenedHandle, TimeSpec, WriteTarget,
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

/// The options a caller fills can gain a field in a later minor release, so a caller builds
/// them from their default and sets the fields it needs.
///
/// ```
/// use std::collections::BTreeMap;
/// use wasiverse::{Cache, Determinism, Grant, Mount, MountSource, Root, RunOptions};
/// use wasiverse::{SessionOptions, TurnOptions, WasiverseOptions};
///
/// let mut run = RunOptions::default();
/// run.stdin = b"east\n".to_vec();
/// run.grants = vec![Grant::read_only("data", "/data"), Grant::writable("out", "/out")];
/// run.mounts = vec![
///     Mount::read_only(MountSource::Memory(BTreeMap::new()), "/reports"),
///     Mount::writable(MountSource::Memory(BTreeMap::new()), "/scratch"),
/// ];
/// run.root = Some(Root::Private);
/// run.determinism = Determinism::deterministic([7; 32]);
/// let mut session = SessionOptions::default();
/// session.idle_timeout = None;
/// let mut turn = TurnOptions::default();
/// turn.stdin = b"west\n".to_vec();
/// let mut front = WasiverseOptions::default();
/// front.cache = Cache::Off;
/// let mut fixed = Determinism::default();
/// fixed.sort_readdir = true;
/// assert!(run.mounts[1].writable && !run.mounts[0].writable);
/// assert_eq!(run.mounts[0].sandbox_path, "/reports");
/// ```
#[cfg(doctest)]
struct OptionsCanGrow;

/// The file layer's types are this crate's: a provider builds its answers with their
/// constructors.
///
/// ```
/// use wasiverse::{DirEntry, DirPage, FileStat, FileType, FsReply, OpenFlags, OpenedHandle};
///
/// let stat = FileStat::new(FileType::CharacterDevice, 9, 0, 0);
/// assert_eq!((stat.file_type, stat.ino, stat.nlink), (FileType::CharacterDevice, 9, 1));
/// let opened = FsReply::Opened(OpenedHandle::new(3, FileStat::regular(7, 12, 0)));
/// let entry = DirEntry::new("a.txt", FileType::RegularFile, 7);
/// let page = FsReply::DirPage(DirPage::new(vec![entry], None));
/// let mut flags = OpenFlags::default();
/// flags.create = true;
/// # let _ = (opened, page, flags);
/// ```
#[cfg(doctest)]
struct FileTypesCanGrow;

/// The fields of a request, an event, an error, or an ending the library makes can grow, so an
/// arm that names them ends with `..`.
///
/// ```
/// use wasiverse::{Error, Event, Feature, FsRequest};
///
/// fn close(request: &FsRequest) -> Option<bool> {
///     match request {
///         FsRequest::Close { commit, .. } => Some(*commit),
///         _ => None,
///     }
/// }
/// fn mount(event: &Event) -> Option<&str> {
///     match event {
///         Event::File { mount, .. } => Some(mount),
///         _ => None,
///     }
/// }
/// fn name(err: &Error) -> Option<&str> {
///     match err {
///         Error::UnknownProgram { name, .. } => Some(name),
///         Error::SessionEnded { reason, .. } => Some(reason),
///         _ => None,
///     }
/// }
/// fn with(feature: &Feature) -> usize {
///     match feature {
///         Feature::Sessions { with, .. } => with.len(),
///         _ => 0,
///     }
/// }
/// fn trap(stop: &wasiverse::StopReason) -> Option<&str> {
///     match stop {
///         wasiverse::StopReason::Trap { message, .. } => Some(message),
///         _ => None,
///     }
/// }
/// fn line(end: &wasiverse::SessionEnd) -> Option<&str> {
///     match end {
///         wasiverse::SessionEnd::CwdNotEntered { line, .. } => Some(line),
///         _ => None,
///     }
/// }
/// # let _ = (close, mount, name, with, trap, line);
/// ```
///
/// A caller builds the errors a tool, a gate, or a check returns.
///
/// ```
/// let failed = wasiverse::Error::ToolError { message: "no such row".into() };
/// let denied = wasiverse::Error::ToolDenied { message: "not today".into() };
/// let invalid = wasiverse::Error::Invalid { message: "empty".into() };
/// # let _ = (failed, denied, invalid);
/// ```
#[cfg(doctest)]
struct VariantFieldsCanGrow;

/// A run moves between threads and is not shared between them: one thread steps it at a time.
///
/// ```
/// fn moved<T: Send>() {}
/// moved::<wasiverse::Run>();
/// ```
///
/// ```compile_fail,E0277
/// fn shared<T: Sync>() {}
/// shared::<wasiverse::Run>();
/// ```
#[cfg(doctest)]
struct ARunMovesAndIsNotShared;

/// A callback keeps its function to itself: a caller makes one with `new` and hands it over,
/// so the crate may change how it holds the function.
///
/// ```
/// let output = wasiverse::OnOutput::new(|_| {});
/// let host = wasiverse::OnHostCall::new(|_| None);
/// let gate = wasiverse::Gate::new(|_| Ok(true));
/// # let _ = (output, host, gate);
/// ```
///
/// ```compile_fail,E0616
/// let output = wasiverse::OnOutput::new(|_| {});
/// let _ = output.0;
/// ```
///
/// ```compile_fail,E0616
/// let host = wasiverse::OnHostCall::new(|_| None);
/// let _ = host.0;
/// ```
///
/// ```compile_fail,E0616
/// let gate = wasiverse::Gate::new(|_| Ok(true));
/// let _ = gate.0;
/// ```
///
/// ```compile_fail,E0603
/// fn held(f: Box<wasiverse::tools::GateFn>) {}
/// ```
///
/// ```compile_fail,E0603
/// fn held(f: Box<wasiverse::tools::ToolFn>) {}
/// ```
#[cfg(doctest)]
struct CallbacksKeepTheirFunction;
