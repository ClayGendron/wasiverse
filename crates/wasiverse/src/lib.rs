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

/// The options a caller fills can gain a field, and the enums a caller names can gain a case,
/// in a later minor release: a caller builds options from their default and sets the fields it
/// needs, and a `match` on one of the enums ends with an arm for the rest.
///
/// ```
/// use std::collections::BTreeMap;
/// use std::time::Duration;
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
/// # let _ = Duration::ZERO;
/// ```
///
/// ```compile_fail,E0639
/// let opts = wasiverse::RunOptions { stdin: vec![], ..Default::default() };
/// ```
///
/// ```compile_fail,E0639
/// let opts = wasiverse::SessionOptions { idle_timeout: None, ..Default::default() };
/// ```
///
/// ```compile_fail,E0639
/// let opts = wasiverse::TurnOptions { stdin: vec![], ..Default::default() };
/// ```
///
/// ```compile_fail,E0639
/// let opts = wasiverse::WasiverseOptions { pooling: true, ..Default::default() };
/// ```
///
/// ```compile_fail,E0639
/// let fixed = wasiverse::Determinism { sort_readdir: true, ..Default::default() };
/// ```
///
/// ```compile_fail,E0639
/// let grant = wasiverse::Grant {
///     host_path: "data".into(),
///     sandbox_path: "/data".into(),
///     writable: false,
/// };
/// ```
///
/// ```compile_fail,E0639
/// let mount = wasiverse::Mount {
///     sandbox_path: "/reports".into(),
///     writable: false,
///     source: wasiverse::MountSource::Zip("reports.zip".into()),
/// };
/// ```
///
/// ```compile_fail,E0004
/// fn name(source: &wasiverse::MountSource) -> &str {
///     match source {
///         wasiverse::MountSource::Memory(_) => "memory",
///         wasiverse::MountSource::Zip(_) => "zip",
///         wasiverse::MountSource::Provider(_) => "provider",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(root: &wasiverse::Root) -> &str {
///     match root {
///         wasiverse::Root::Private => "private",
///         wasiverse::Root::Folder(_) => "folder",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(cache: &wasiverse::Cache) -> &str {
///     match cache {
///         wasiverse::Cache::Default => "default",
///         wasiverse::Cache::Folder(_) => "folder",
///         wasiverse::Cache::Off => "off",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(from: &wasiverse::SnapshotFrom) -> &str {
///     match from {
///         wasiverse::SnapshotFrom::Code(_) => "code",
///         wasiverse::SnapshotFrom::Packages(_) => "packages",
///         wasiverse::SnapshotFrom::AllPackages => "all",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(entry: &wasiverse::Entrypoint) -> &str {
///     match entry {
///         wasiverse::Entrypoint::Command => "command",
///         wasiverse::Entrypoint::Reactor => "reactor",
///         wasiverse::Entrypoint::Export(_) => "export",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(results: wasiverse::results::Results) -> &'static str {
///     match results {
///         wasiverse::results::Results::Off => "off",
///         wasiverse::results::Results::Values => "values",
///         wasiverse::results::Results::Figures => "figures",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(data: &wasiverse::results::DisplayData) -> &str {
///     match data {
///         wasiverse::results::DisplayData::Text(_) => "text",
///         wasiverse::results::DisplayData::Bytes(_) => "bytes",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(keep: wasiverse::OutputKeep) -> &'static str {
///     match keep {
///         wasiverse::OutputKeep::Head => "head",
///         wasiverse::OutputKeep::Tail => "tail",
///     }
/// }
/// ```
///
/// What a run or a tool call hands back can gain a field too, so a caller reads it and does not
/// build it.
///
/// ```compile_fail,E0639
/// fn call(tool: wasiverse::Tool) -> wasiverse::ToolCall {
///     wasiverse::ToolCall {
///         seq: 1,
///         tool,
///         arguments: wasiverse::tools::Value::Null,
///         request_bytes: 0,
///     }
/// }
/// ```
#[cfg(doctest)]
struct OptionsCanGrow;

/// The file layer's types are this crate's: a provider builds its answers with their
/// constructors, and a `match` on a request's parts ends with an arm for the rest, so a later
/// minor release can add a field or a case.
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
///
/// ```compile_fail,E0639
/// let stat = wasiverse::FileStat {
///     dev: 1,
///     ino: 7,
///     file_type: wasiverse::FileType::RegularFile,
///     nlink: 1,
///     size: 0,
///     atim_ns: 0,
///     mtim_ns: 0,
///     ctim_ns: 0,
/// };
/// ```
///
/// ```compile_fail,E0639
/// let entry = wasiverse::DirEntry {
///     name: "a.txt".into(),
///     file_type: wasiverse::FileType::RegularFile,
///     ino: 7,
/// };
/// ```
///
/// ```compile_fail,E0639
/// let page = wasiverse::DirPage { entries: vec![], next_cursor: None };
/// ```
///
/// ```compile_fail,E0639
/// let opened = wasiverse::OpenedHandle { handle: 3, stat: wasiverse::FileStat::regular(7, 0, 0) };
/// ```
///
/// ```compile_fail,E0639
/// let flags = wasiverse::OpenFlags { create: true, ..Default::default() };
/// ```
///
/// ```compile_fail,E0639
/// let flags = wasiverse::FdFlags { append: true, ..Default::default() };
/// ```
///
/// ```compile_fail,E0639
/// let fault = wasiverse::FileFault {
///     method: "open".into(),
///     path: "/data/a.txt".into(),
///     error: "gone".into(),
/// };
/// ```
///
/// ```compile_fail,E0639
/// fn refused(w: wasiverse::RefusedWrite) -> wasiverse::RefusedWrite {
///     wasiverse::RefusedWrite { ..w }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(errno: wasiverse::Errno) -> &'static str {
///     use wasiverse::Errno::*;
///     match errno {
///         Success | TooBig | Acces | AddrInUse | AddrNotAvail | AfNoSupport | Again | Already
///         | Badf | BadMsg | Busy | Canceled | Child | ConnAborted | ConnRefused | ConnReset
///         | Deadlk | DestAddrReq | Dom | Dquot | Exist | Fault | Fbig | HostUnreach | Idrm
///         | Ilseq | InProgress | Intr | Inval | Io | IsConn | IsDir | Loop | Mfile | Mlink
///         | MsgSize | MultiHop | NameTooLong | NetDown | NetReset | NetUnreach | Nfile
///         | NoBufs | NoDev | NoEnt | NoExec | NoLck | NoLink | NoMem | NoMsg | NoProtoOpt
///         | NoSpc | NoSys | NotConn | NotDir | NotEmpty | NotRecoverable | NotSock | NotSup
///         | NotTy | Nxio | Overflow | OwnerDead | Perm | Pipe | Proto | ProtoNoSupport
///         | Prototype | Range | Rofs | SPipe | Srch | Stale | TimedOut | TxtBsy | Xdev
///         | NotCapable => "errno",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(kind: wasiverse::FileType) -> &'static str {
///     use wasiverse::FileType::*;
///     match kind {
///         Unknown | BlockDevice | CharacterDevice | Directory | RegularFile | SocketDgram
///         | SocketStream | SymbolicLink => "kind",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(access: wasiverse::AccessMode) -> &'static str {
///     match access {
///         wasiverse::AccessMode::ReadOnly => "read",
///         wasiverse::AccessMode::WriteOnly => "write",
///         wasiverse::AccessMode::ReadWrite => "both",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(target: wasiverse::WriteTarget) -> &'static str {
///     match target {
///         wasiverse::WriteTarget::At(_) => "at",
///         wasiverse::WriteTarget::Append => "append",
///     }
/// }
/// ```
///
/// ```compile_fail,E0004
/// fn name(time: wasiverse::TimeSpec) -> &'static str {
///     match time {
///         wasiverse::TimeSpec::Omit => "omit",
///         wasiverse::TimeSpec::Now => "now",
///         wasiverse::TimeSpec::TimestampNs(_) => "at",
///     }
/// }
/// ```
#[cfg(doctest)]
struct FileTypesCanGrow;

/// The fields of a request, an event, an error, or an ending the library makes can grow too: an
/// arm that names them ends with `..`. A caller builds a request with its constructor, never by
/// its fields, and only the library builds an event, one of these errors, or an ending that
/// carries text.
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
/// ```compile_fail,E0638
/// fn close(request: &wasiverse::FsRequest) -> bool {
///     match request {
///         wasiverse::FsRequest::Close { mount_id, handle, commit } => *commit,
///         _ => false,
///     }
/// }
/// ```
///
/// ```compile_fail,E0638
/// fn mount(event: &wasiverse::Event) -> Option<&str> {
///     match event {
///         wasiverse::Event::File { mount, request } => Some(mount),
///         _ => None,
///     }
/// }
/// ```
///
/// ```compile_fail,E0638
/// fn ended(err: &wasiverse::Error) -> Option<&str> {
///     match err {
///         wasiverse::Error::SessionEnded { reason } => Some(reason),
///         _ => None,
///     }
/// }
/// ```
///
/// ```compile_fail,E0638
/// fn with(feature: &wasiverse::Feature) -> usize {
///     match feature {
///         wasiverse::Feature::Sessions { with } => with.len(),
///         _ => 0,
///     }
/// }
/// ```
///
/// ```compile_fail,E0638
/// fn trap(stop: &wasiverse::StopReason) -> Option<&str> {
///     match stop {
///         wasiverse::StopReason::Trap { message } => Some(message),
///         _ => None,
///     }
/// }
/// ```
///
/// ```compile_fail,E0638
/// fn line(end: &wasiverse::SessionEnd) -> Option<&str> {
///     match end {
///         wasiverse::SessionEnd::CwdNotEntered { line } => Some(line),
///         _ => None,
///     }
/// }
/// ```
///
/// ```compile_fail,E0639
/// let request = wasiverse::FsRequest::Close { mount_id: 0, handle: 1, commit: true };
/// ```
///
/// ```compile_fail,E0639
/// let stop = wasiverse::StopReason::Trap { message: "stack overflow".into() };
/// ```
///
/// ```compile_fail,E0639
/// let end = wasiverse::SessionEnd::CwdNotEntered { line: "wasiverse: cannot enter".into() };
/// ```
///
/// ```compile_fail,E0639
/// let err = wasiverse::Error::NotDownloaded { program: "jq".into() };
/// ```
///
/// A caller still builds the errors a tool, a gate, or a check returns.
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
