#![forbid(unsafe_code)]
//! WASI preview1 constants, ABI types, error codes, and filesystem call records.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use thiserror::Error;

/// Standard WASI preview1 errno values.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u16)]
pub enum Errno {
    Success = 0,
    TooBig = 1,
    Acces = 2,
    AddrInUse = 3,
    AddrNotAvail = 4,
    AfNoSupport = 5,
    Again = 6,
    Already = 7,
    Badf = 8,
    BadMsg = 9,
    Busy = 10,
    Canceled = 11,
    Child = 12,
    ConnAborted = 13,
    ConnRefused = 14,
    ConnReset = 15,
    Deadlk = 16,
    DestAddrReq = 17,
    Dom = 18,
    Dquot = 19,
    Exist = 20,
    Fault = 21,
    Fbig = 22,
    HostUnreach = 23,
    Idrm = 24,
    Ilseq = 25,
    InProgress = 26,
    Intr = 27,
    Inval = 28,
    Io = 29,
    IsConn = 30,
    IsDir = 31,
    Loop = 32,
    Mfile = 33,
    Mlink = 34,
    MsgSize = 35,
    MultiHop = 36,
    NameTooLong = 37,
    NetDown = 38,
    NetReset = 39,
    NetUnreach = 40,
    Nfile = 41,
    NoBufs = 42,
    NoDev = 43,
    NoEnt = 44,
    NoExec = 45,
    NoLck = 46,
    NoLink = 47,
    NoMem = 48,
    NoMsg = 49,
    NoProtoOpt = 50,
    NoSpc = 51,
    NoSys = 52,
    NotConn = 53,
    NotDir = 54,
    NotEmpty = 55,
    NotRecoverable = 56,
    NotSock = 57,
    NotSup = 58,
    NotTy = 59,
    Nxio = 60,
    Overflow = 61,
    OwnerDead = 62,
    Perm = 63,
    Pipe = 64,
    Proto = 65,
    ProtoNoSupport = 66,
    Prototype = 67,
    Range = 68,
    Rofs = 69,
    SPipe = 70,
    Srch = 71,
    Stale = 72,
    TimedOut = 73,
    TxtBsy = 74,
    Xdev = 75,
    NotCapable = 76,
}

impl Errno {
    #[inline]
    pub const fn as_u16(self) -> u16 {
        self as u16
    }

    #[inline]
    pub const fn as_i32(self) -> i32 {
        self as i32
    }

    pub const fn from_u16(raw: u16) -> Option<Self> {
        Some(match raw {
            0 => Self::Success,
            1 => Self::TooBig,
            2 => Self::Acces,
            6 => Self::Again,
            8 => Self::Badf,
            10 => Self::Busy,
            11 => Self::Canceled,
            19 => Self::Dquot,
            20 => Self::Exist,
            21 => Self::Fault,
            22 => Self::Fbig,
            25 => Self::Ilseq,
            27 => Self::Intr,
            28 => Self::Inval,
            29 => Self::Io,
            31 => Self::IsDir,
            32 => Self::Loop,
            33 => Self::Mfile,
            37 => Self::NameTooLong,
            44 => Self::NoEnt,
            48 => Self::NoMem,
            51 => Self::NoSpc,
            52 => Self::NoSys,
            54 => Self::NotDir,
            55 => Self::NotEmpty,
            58 => Self::NotSup,
            60 => Self::Nxio,
            61 => Self::Overflow,
            63 => Self::Perm,
            64 => Self::Pipe,
            69 => Self::Rofs,
            70 => Self::SPipe,
            72 => Self::Stale,
            73 => Self::TimedOut,
            75 => Self::Xdev,
            76 => Self::NotCapable,
            _ => return None,
        })
    }

    pub fn from_io_error(err: &std::io::Error) -> Self {
        use std::io::ErrorKind;
        match err.kind() {
            ErrorKind::NotFound => Self::NoEnt,
            ErrorKind::PermissionDenied => Self::Acces,
            ErrorKind::AlreadyExists => Self::Exist,
            ErrorKind::InvalidInput => Self::Inval,
            ErrorKind::NotADirectory => Self::NotDir,
            ErrorKind::IsADirectory => Self::IsDir,
            ErrorKind::DirectoryNotEmpty => Self::NotEmpty,
            ErrorKind::BrokenPipe => Self::Pipe,
            ErrorKind::WouldBlock => Self::Again,
            ErrorKind::TimedOut => Self::TimedOut,
            ErrorKind::Interrupted => Self::Intr,
            ErrorKind::Unsupported => Self::NotSup,
            ErrorKind::OutOfMemory => Self::NoMem,
            ErrorKind::ReadOnlyFilesystem => Self::Rofs,
            ErrorKind::CrossesDevices => Self::Xdev,
            ErrorKind::StorageFull => Self::NoSpc,
            ErrorKind::FileTooLarge => Self::Fbig,
            ErrorKind::ResourceBusy => Self::Busy,
            ErrorKind::InvalidFilename => Self::NameTooLong,
            _ => Self::Io,
        }
    }
}

/// WASI preview1 file type discriminants.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum FileType {
    Unknown = 0,
    BlockDevice = 1,
    CharacterDevice = 2,
    Directory = 3,
    RegularFile = 4,
    SocketDgram = 5,
    SocketStream = 6,
    SymbolicLink = 7,
}

impl FileType {
    #[inline]
    pub const fn as_u8(self) -> u8 {
        self as u8
    }
}

/// WASI preview1 `oflags` bitmask.
pub mod oflags {
    pub const CREAT: u16 = 1 << 0;
    pub const DIRECTORY: u16 = 1 << 1;
    pub const EXCL: u16 = 1 << 2;
    pub const TRUNC: u16 = 1 << 3;
    pub const ALL: u16 = CREAT | DIRECTORY | EXCL | TRUNC;
}

/// WASI preview1 `fdflags` bitmask.
pub mod fdflags {
    pub const APPEND: u16 = 1 << 0;
    pub const DSYNC: u16 = 1 << 1;
    pub const NONBLOCK: u16 = 1 << 2;
    pub const RSYNC: u16 = 1 << 3;
    pub const SYNC: u16 = 1 << 4;
    pub const ALL: u16 = APPEND | DSYNC | NONBLOCK | RSYNC | SYNC;
}

/// WASI preview1 `lookupflags` bitmask.
pub mod lookupflags {
    pub const SYMLINK_FOLLOW: u32 = 1 << 0;
}

/// WASI preview1 `fstflags` bitmask for `set_times`.
pub mod fstflags {
    pub const ATIM: u16 = 1 << 0;
    pub const ATIM_NOW: u16 = 1 << 1;
    pub const MTIM: u16 = 1 << 2;
    pub const MTIM_NOW: u16 = 1 << 3;
    pub const ALL: u16 = ATIM | ATIM_NOW | MTIM | MTIM_NOW;
}

/// WASI preview1 `rights` bitmask constants.
pub mod rights {
    pub const FD_DATASYNC: u64 = 1 << 0;
    pub const FD_READ: u64 = 1 << 1;
    pub const FD_SEEK: u64 = 1 << 2;
    pub const FD_FDSTAT_SET_FLAGS: u64 = 1 << 3;
    pub const FD_SYNC: u64 = 1 << 4;
    pub const FD_TELL: u64 = 1 << 5;
    pub const FD_WRITE: u64 = 1 << 6;
    pub const FD_ADVISE: u64 = 1 << 7;
    pub const FD_ALLOCATE: u64 = 1 << 8;
    pub const PATH_CREATE_DIRECTORY: u64 = 1 << 9;
    pub const PATH_CREATE_FILE: u64 = 1 << 10;
    pub const PATH_LINK_SOURCE: u64 = 1 << 11;
    pub const PATH_LINK_TARGET: u64 = 1 << 12;
    pub const PATH_OPEN: u64 = 1 << 13;
    pub const FD_READDIR: u64 = 1 << 14;
    pub const PATH_READLINK: u64 = 1 << 15;
    pub const PATH_RENAME_SOURCE: u64 = 1 << 16;
    pub const PATH_RENAME_TARGET: u64 = 1 << 17;
    pub const PATH_FILESTAT_GET: u64 = 1 << 18;
    pub const PATH_FILESTAT_SET_SIZE: u64 = 1 << 19;
    pub const PATH_FILESTAT_SET_TIMES: u64 = 1 << 20;
    pub const FD_FILESTAT_GET: u64 = 1 << 21;
    pub const FD_FILESTAT_SET_SIZE: u64 = 1 << 22;
    pub const FD_FILESTAT_SET_TIMES: u64 = 1 << 23;
    pub const PATH_SYMLINK: u64 = 1 << 24;
    pub const PATH_REMOVE_DIRECTORY: u64 = 1 << 25;
    pub const PATH_UNLINK_FILE: u64 = 1 << 26;
    pub const POLL_FD_READWRITE: u64 = 1 << 27;
    pub const SOCK_SHUTDOWN: u64 = 1 << 28;
    pub const SOCK_ACCEPT: u64 = 1 << 29;

    pub const ALL: u64 = (1 << 30) - 1;
    pub const WRITE_MASK: u64 = FD_WRITE
        | FD_ALLOCATE
        | FD_DATASYNC
        | FD_SYNC
        | FD_FILESTAT_SET_SIZE
        | FD_FILESTAT_SET_TIMES
        | PATH_CREATE_DIRECTORY
        | PATH_CREATE_FILE
        | PATH_LINK_SOURCE
        | PATH_LINK_TARGET
        | PATH_RENAME_SOURCE
        | PATH_RENAME_TARGET
        | PATH_FILESTAT_SET_SIZE
        | PATH_FILESTAT_SET_TIMES
        | PATH_SYMLINK
        | PATH_REMOVE_DIRECTORY
        | PATH_UNLINK_FILE;

    pub const FILE_RO: u64 = (ALL & !WRITE_MASK) & !FD_READDIR;
    pub const FILE_RW: u64 = ALL & !FD_READDIR;
    pub const DIR_RO: u64 = (ALL & !WRITE_MASK) & !(FD_SEEK | FD_READ | FD_WRITE);
    pub const DIR_RW: u64 =
        ALL & !(FD_SEEK | FD_READ | FD_WRITE | FD_ALLOCATE | FD_FILESTAT_SET_SIZE);
}

/// WASI preview1 clock IDs.
pub mod clockid {
    pub const REALTIME: u32 = 0;
    pub const MONOTONIC: u32 = 1;
    pub const PROCESS_CPUTIME_ID: u32 = 2;
    pub const THREAD_CPUTIME_ID: u32 = 3;
}

/// WASI preview1 `whence` values for `fd_seek`.
pub mod whence {
    pub const SET: u8 = 0;
    pub const CUR: u8 = 1;
    pub const END: u8 = 2;
}

/// WASI preview1 `poll_oneoff` event types and flags.
pub mod eventtype {
    pub const CLOCK: u8 = 0;
    pub const FD_READ: u8 = 1;
    pub const FD_WRITE: u8 = 2;
}

pub mod subclockflags {
    pub const ABSTIME: u16 = 1 << 0;
}

/// Protocol and resource ceilings enforced before any host allocation.
pub const MAX_PATH_BYTES: usize = 4096;
pub const MAX_NAME_BYTES: usize = 255;
pub const MAX_IOVECS: usize = 1024;
pub const MAX_SUBSCRIPTIONS: usize = 4096;
pub const PREAD_CHUNK_BYTES: usize = 64 * 1024;
pub const MAX_RECORDED_FAULTS: usize = 1000;
pub const MAX_RECORDED_REFUSALS: usize = 1000;
/// A fault's reason is kept to this many characters, so a long error cannot fill the record.
pub const MAX_FAULT_REASON_CHARS: usize = 200;
pub const DEFAULT_MAX_OPEN_FILES: usize = 1024;
pub const DEFAULT_MAX_FILE_CALLS: u64 = 10_000;

/// File metadata returned by `stat` operations.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileStat {
    pub dev: u64,
    pub ino: u64,
    pub file_type: FileType,
    pub nlink: u64,
    pub size: u64,
    pub atim_ns: u64,
    pub mtim_ns: u64,
    pub ctim_ns: u64,
}

impl FileStat {
    pub fn regular(ino: u64, size: u64, mtim_ns: u64) -> Self {
        Self {
            dev: 1,
            ino,
            file_type: FileType::RegularFile,
            nlink: 1,
            size,
            atim_ns: mtim_ns,
            mtim_ns,
            ctim_ns: mtim_ns,
        }
    }

    pub fn directory(ino: u64, mtim_ns: u64) -> Self {
        Self {
            dev: 1,
            ino,
            file_type: FileType::Directory,
            nlink: 1,
            size: 0,
            atim_ns: mtim_ns,
            mtim_ns,
            ctim_ns: mtim_ns,
        }
    }

    pub fn symlink(ino: u64, size: u64, mtim_ns: u64) -> Self {
        Self {
            dev: 1,
            ino,
            file_type: FileType::SymbolicLink,
            nlink: 1,
            size,
            atim_ns: mtim_ns,
            mtim_ns,
            ctim_ns: mtim_ns,
        }
    }

    /// Return a deterministic copy with normalized device and link count, and `time_ns` as each
    /// of its timestamps.
    pub fn normalized(&self, time_ns: u64) -> Self {
        Self {
            dev: 0,
            ino: self.ino,
            file_type: self.file_type,
            nlink: 1,
            size: self.size,
            atim_ns: time_ns,
            mtim_ns: time_ns,
            ctim_ns: time_ns,
        }
    }
}

/// One directory entry returned from a paged `readdir_page` query.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DirEntry {
    pub name: String,
    pub file_type: FileType,
    pub ino: u64,
}

/// Page of directory entries with an opaque continuation cursor.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DirPage {
    pub entries: Vec<DirEntry>,
    pub next_cursor: Option<String>,
}

/// Recorded provider fault observed during a call.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileFault {
    pub method: String,
    pub path: String,
    pub error: String,
}

/// Recorded refused write operation observed during a call.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RefusedWrite {
    pub mount: String,
    pub method: String,
    pub paths: Vec<String>,
    pub errno: Errno,
    pub at: String,
    pub cause: String,
}

/// Complete accounting record of filesystem calls, faults, and refused writes.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct FileRecord {
    pub calls: BTreeMap<String, u64>,
    pub faults: Vec<FileFault>,
    pub refused: Vec<RefusedWrite>,
    pub refused_total: u64,
}

impl FileRecord {
    pub fn record_call(&mut self, method: &str) {
        *self.calls.entry(method.to_string()).or_insert(0) += 1;
    }

    pub fn record_fault(&mut self, method: &str, path: &str, error: impl Into<String>) {
        if self.faults.len() < MAX_RECORDED_FAULTS {
            let mut error = error.into();
            if let Some((cut, _)) = error.char_indices().nth(MAX_FAULT_REASON_CHARS) {
                error.truncate(cut);
            }
            self.faults.push(FileFault {
                method: method.to_string(),
                path: path.to_string(),
                error,
            });
        }
    }

    pub fn record_refused(
        &mut self,
        mount: &str,
        method: &str,
        paths: Vec<String>,
        errno: Errno,
        at: &str,
        cause: &str,
    ) {
        self.refused_total += 1;
        if self.refused.len() < MAX_RECORDED_REFUSALS {
            self.refused.push(RefusedWrite {
                mount: mount.to_string(),
                method: method.to_string(),
                paths,
                errno,
                at: at.to_string(),
                cause: cause.to_string(),
            });
        }
    }
}

/// Special trap sentinel raised internally by WASI preview1 syscalls to end execution cleanly.
#[derive(Debug, Error)]
pub enum WasiExit {
    /// Guest called `proc_exit(code)` (status masked to `0..=255`).
    #[error("the program exited with status {0}")]
    ProcExit(u8),
    /// Guest exceeded the configured `max_file_calls` budget.
    #[error("out of file calls")]
    OutOfFileCalls,
    /// Guest passed an invalid ABI argument (misaligned pointer or invalid discriminant).
    #[error("WASI ABI error: {0}")]
    AbiViolation(String),
}

#[cfg(test)]
mod record_tests {
    use super::*;

    #[test]
    fn the_record_keeps_the_first_faults_and_refusals_and_counts_every_refusal() {
        let mut record = FileRecord::default();
        for i in 0..MAX_RECORDED_FAULTS + 5 {
            record.record_fault("open", &format!("/m/{i}"), "boom");
            record.record_refused(
                "/m",
                "close",
                vec![format!("/m/{i}")],
                Errno::Io,
                "close",
                "refused",
            );
        }
        assert_eq!(MAX_RECORDED_FAULTS, 1000);
        assert_eq!(MAX_RECORDED_REFUSALS, 1000);
        assert_eq!(record.faults.len(), MAX_RECORDED_FAULTS);
        assert_eq!(record.faults.last().unwrap().path, "/m/999");
        assert_eq!(record.refused.len(), MAX_RECORDED_REFUSALS);
        assert_eq!(record.refused.last().unwrap().paths, ["/m/999"]);
        assert_eq!(record.refused_total, 1005);
    }

    #[test]
    fn a_faults_reason_is_cut_to_its_first_two_hundred_characters() {
        let mut record = FileRecord::default();
        let long: String = "é".repeat(150) + &"x".repeat(150);
        record.record_fault("open", "/m/a", long.clone());
        record.record_fault("open", "/m/b", "short");
        assert_eq!(MAX_FAULT_REASON_CHARS, 200);
        assert_eq!(
            record.faults[0].error,
            long.chars().take(200).collect::<String>()
        );
        assert_eq!(record.faults[1].error, "short");
    }
}
