#![forbid(unsafe_code)]
//! Pure-Rust 46-function WASI preview1 implementation with handle-based virtual filesystems,
//! deterministic boundary controls, and host-yield step-machine support.
//!
//! This crate is a part of `wasiverse`. It is published only because `wasiverse` depends on it,
//! and it may change in any release. Depend on `wasiverse` instead. The file types `wasiverse`
//! re-exports from here are its API, and change only as it does.

pub mod determinism;
pub mod fs;
pub mod mem_fs;
#[cfg(feature = "os-fs")]
pub mod os_fs;
pub mod output;
pub mod path;
pub mod state;
pub mod syscalls;
pub mod types;
mod words;
pub mod zip_fs;

pub use determinism::{
    ClockMode, Determinism, DeterminismState, FIXED_REALTIME_START_NS, RandomMode,
};
pub use fs::{
    AccessMode, FdFlags, FsError, FsHandle, FsReply, FsRequest, HandleFs, MountId, OpenFlags,
    OpenedHandle, OutputStream, StagedByteBudget, TimeSpec, WasiHostAccess, WasiHostReply,
    WasiHostRequest, WriteTarget,
};
pub use mem_fs::MemFs;
#[cfg(feature = "os-fs")]
pub use os_fs::HostDirFs;
pub use output::{DEFAULT_OUTPUT_BYTES, OutputBuffer, OutputKeep};
pub use path::{
    ResolvedPath, check_rename_descendant_length, compute_nested_mounts,
    normalize_guest_mount_path, resolve_guest_path,
};
pub use state::{
    DEFAULT_MAX_STAGED_BYTES, MountBackend, MountSpec, OpenHandleInfo, WasiConfig, WasiState,
};
pub use syscalls::{ALL_WASI_P1_FUNCTIONS, register_wasi_p1};
pub use types::{
    DEFAULT_MAX_FILE_CALLS, DEFAULT_MAX_OPEN_FILES, DirEntry, DirPage, Errno, FileFault,
    FileRecord, FileStat, FileType, MAX_FAULT_REASON_CHARS, MAX_IOVECS, MAX_NAME_BYTES,
    MAX_PATH_BYTES, MAX_RECORDED_FAULTS, MAX_RECORDED_REFUSALS, MAX_SUBSCRIPTIONS,
    PREAD_CHUNK_BYTES, RefusedWrite, WasiExit,
};
pub use words::{RefusedAt, RefusedCause, UnknownWord, parse_word};
pub use zip_fs::ZipFs;
