#![forbid(unsafe_code)]
//! Pure-Rust 46-function WASI preview1 implementation with handle-based virtual filesystems,
//! deterministic boundary controls, and host-yield step-machine support.
//!
//! This crate is a part of `wasiverse`. It is published only because `wasiverse` depends on it,
//! and it may change in any release. Depend on `wasiverse` instead. The file types `wasiverse`
//! re-exports from here are its API, and change only as it does.

pub mod determinism;
pub mod fs;
mod host_file;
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
    PREAD_CHUNK_BYTES, RefusedWrite, WasiExit, append_failures,
};
pub use words::{RefusedAt, RefusedCause, UnknownWord, parse_word};
pub use zip_fs::ZipFs;

#[cfg(unix)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum UnixOpenKind {
    #[cfg(feature = "os-fs")]
    GrantedFile {
        follow_symlinks: bool,
    },
    #[cfg(feature = "os-fs")]
    GrantedDirTimes,
    ReadOnlyHostFile,
}

#[cfg(unix)]
pub(crate) fn unix_open_flags(kind: UnixOpenKind) -> libc::c_int {
    // `O_NOCTTY` keeps opening a terminal device from making it the host process's controlling
    // terminal.
    match kind {
        #[cfg(feature = "os-fs")]
        UnixOpenKind::GrantedFile { follow_symlinks } => {
            // Open non-blocking so a FIFO swapped in after the metadata check cannot hang.
            let mut flags = libc::O_NONBLOCK | libc::O_NOCTTY;
            if !follow_symlinks {
                flags |= libc::O_NOFOLLOW;
            }
            flags
        }
        #[cfg(feature = "os-fs")]
        UnixOpenKind::GrantedDirTimes => libc::O_DIRECTORY | libc::O_NONBLOCK | libc::O_NOCTTY,
        UnixOpenKind::ReadOnlyHostFile => libc::O_NOCTTY,
    }
}

/// Open a caller-supplied host file read-only without letting a terminal device become the
/// controlling terminal.
pub(crate) fn open_readonly_host_file(path: &std::path::Path) -> std::io::Result<std::fs::File> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt as _;
        std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(unix_open_flags(UnixOpenKind::ReadOnlyHostFile))
            .open(path)
    }
    #[cfg(not(unix))]
    {
        std::fs::File::open(path)
    }
}

#[cfg(all(test, unix))]
mod unix_open_flags_tests {
    use super::{UnixOpenKind, unix_open_flags};

    #[test]
    fn every_host_open_kind_sets_o_noctty_and_its_own_flags() {
        #[cfg(feature = "os-fs")]
        {
            let follow = unix_open_flags(UnixOpenKind::GrantedFile {
                follow_symlinks: true,
            });
            assert_eq!(
                follow & (libc::O_NOCTTY | libc::O_NONBLOCK),
                libc::O_NOCTTY | libc::O_NONBLOCK
            );
            assert_eq!(follow & libc::O_NOFOLLOW, 0);

            let nofollow = unix_open_flags(UnixOpenKind::GrantedFile {
                follow_symlinks: false,
            });
            assert_eq!(
                nofollow & (libc::O_NOCTTY | libc::O_NONBLOCK | libc::O_NOFOLLOW),
                libc::O_NOCTTY | libc::O_NONBLOCK | libc::O_NOFOLLOW
            );

            let dir_times = unix_open_flags(UnixOpenKind::GrantedDirTimes);
            assert_eq!(
                dir_times & (libc::O_NOCTTY | libc::O_DIRECTORY | libc::O_NONBLOCK),
                libc::O_NOCTTY | libc::O_DIRECTORY | libc::O_NONBLOCK
            );
        }

        let readonly = unix_open_flags(UnixOpenKind::ReadOnlyHostFile);
        assert_eq!(readonly & libc::O_NOCTTY, libc::O_NOCTTY);
    }
}
