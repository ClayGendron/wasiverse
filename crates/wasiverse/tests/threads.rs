//! Which public types may move between threads, and which a thread may share. A caller holds a
//! front door, a session, or a run across threads, and hands options, results, and errors from
//! one thread to another; a type that lost `Send` or `Sync` would break that caller with no
//! change to its signatures.

use wasiverse::results::{Display, DisplayData, Results};
use wasiverse::tools::{RunningCalls, ToolBuilder, Value};
use wasiverse::{
    AccessMode, Answer, Cache, CancelHandle, Catalog, Completed, Determinism, DirEntry, DirPage,
    DownloadFrom, DownloadedFile, EngineError, EngineErrorKind, Entrypoint, Errno, Error, Event,
    FdFlags, FileFault, FileRecord, FileStat, FileType, FsError, FsReply, FsRequest, Gate, Grant,
    Mount, MountSource, Next, OnHostCall, OnOutput, OpenFlags, OpenedHandle, OutputChunk,
    OutputKeep, Package, Program, RefusedWrite, Root, Run, RunOptions, Session, SessionOptions,
    Snapshot, SnapshotFrom, SnapshotOrigin, Stats, StoreError, TimeSpec, Tool, ToolCall,
    ToolOutcome, ToolRecord, TurnOptions, Wasiverse, WasiverseOptions, WriteTarget,
};

fn shared<T: Send + Sync>() {}

fn moved<T: Send>() {}

/// A run holds the program's work in progress, which one thread steps at a time: it moves to
/// another thread, and is not shared. The crate's docs hold that it is not `Sync`.
#[test]
fn a_run_moves_between_threads() {
    moved::<Run>();
}

#[test]
fn what_a_caller_holds_across_threads_may_be_shared() {
    shared::<Wasiverse>();
    shared::<Session>();
    shared::<Snapshot>();
    shared::<Catalog>();
    shared::<CancelHandle>();
    shared::<Tool>();
    shared::<Gate>();
    shared::<OnOutput>();
    shared::<OnHostCall>();
    shared::<RunningCalls>();
    shared::<ToolBuilder>();
}

#[test]
fn options_results_and_errors_may_be_shared() {
    shared::<WasiverseOptions>();
    shared::<RunOptions>();
    shared::<SessionOptions>();
    shared::<TurnOptions>();
    shared::<Determinism>();
    shared::<Grant>();
    shared::<Mount>();
    shared::<MountSource>();
    shared::<Root>();
    shared::<Cache>();
    shared::<SnapshotFrom>();
    shared::<DownloadFrom<'static>>();
    shared::<Entrypoint>();
    shared::<OutputKeep>();
    shared::<Results>();
    shared::<Completed>();
    shared::<Stats>();
    shared::<OutputChunk>();
    shared::<Display>();
    shared::<DisplayData>();
    shared::<ToolCall>();
    shared::<ToolOutcome>();
    shared::<ToolRecord>();
    shared::<Value>();
    shared::<Event>();
    shared::<Answer>();
    shared::<Next>();
    shared::<Program>();
    shared::<Package>();
    shared::<DownloadedFile>();
    shared::<SnapshotOrigin>();
    shared::<Error>();
    shared::<EngineError>();
    shared::<EngineErrorKind>();
    shared::<wasiverse::Feature>();
    shared::<wasiverse::KnownNames>();
    shared::<wasiverse::OutputStream>();
    shared::<wasiverse::PrepareStep>();
    shared::<wasiverse::SnapshotOutput>();
    shared::<wasiverse::SnapshotUse>();
    shared::<StoreError>();
}

#[test]
fn the_file_types_may_be_shared() {
    shared::<FsRequest>();
    shared::<FsReply>();
    shared::<FsError>();
    shared::<Errno>();
    shared::<FileRecord>();
    shared::<FileFault>();
    shared::<RefusedWrite>();
    shared::<wasiverse::RefusedAt>();
    shared::<wasiverse::RefusedCause>();
    shared::<wasiverse::StopReason>();
    shared::<wasiverse::SessionEnd>();
    shared::<wasiverse::ShutdownOutcome>();
    shared::<wasiverse::UnknownWord>();
    shared::<AccessMode>();
    shared::<DirEntry>();
    shared::<DirPage>();
    shared::<FdFlags>();
    shared::<FileStat>();
    shared::<FileType>();
    shared::<OpenFlags>();
    shared::<OpenedHandle>();
    shared::<TimeSpec>();
    shared::<WriteTarget>();
}
