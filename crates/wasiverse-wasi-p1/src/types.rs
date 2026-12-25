#![forbid(unsafe_code)]
//! WASI preview1 constants, ABI types, error codes, and filesystem call records.

use crate::words::{RefusedAt, RefusedCause};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use thiserror::Error;

/// The error a file operation answers a program with, by its WASI number, such as `Noent` for
/// "no such file" or `Rofs` for a read-only folder.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u16)]
#[non_exhaustive]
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

    /// The errno that matches an I/O error of the host's.
    pub fn from_io_error(err: &std::io::Error) -> Self {
        use std::io::ErrorKind;
        // No kind stands for these. The system or the process has as many files open as it may.
        #[cfg(unix)]
        match err.raw_os_error() {
            Some(libc::EMFILE) => return Self::Mfile,
            Some(libc::ENFILE) => return Self::Nfile,
            _ => {}
        }
        // ERROR_TOO_MANY_OPEN_FILES.
        #[cfg(windows)]
        if err.raw_os_error() == Some(4) {
            return Self::Mfile;
        }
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

/// What kind of file a file's details or a folder's entry describe, by its WASI number.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
#[non_exhaustive]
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

/// A file's details, as a provider answers an open or a `stat`. Times are nanoseconds since
/// 1970.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct FileStat {
    /// The device the file is on.
    pub dev: u64,
    /// The file's number on its device, the same for every path that names it.
    pub ino: u64,
    pub file_type: FileType,
    /// How many paths name the file.
    pub nlink: u64,
    /// The file's size in bytes.
    pub size: u64,
    /// When the file was last read.
    pub atim_ns: u64,
    /// When the file's bytes last changed.
    pub mtim_ns: u64,
    /// When the file's details last changed.
    pub ctim_ns: u64,
}

impl FileStat {
    /// A file of the kind `file_type`, of `size` bytes, numbered `ino` on device 1, with one
    /// path, and whose times are all `mtim_ns`. Its fields may be set after.
    pub fn new(file_type: FileType, ino: u64, size: u64, mtim_ns: u64) -> Self {
        Self {
            dev: 1,
            ino,
            file_type,
            nlink: 1,
            size,
            atim_ns: mtim_ns,
            mtim_ns,
            ctim_ns: mtim_ns,
        }
    }

    /// A regular file of `size` bytes, numbered `ino`, whose times are all `mtim_ns`.
    pub fn regular(ino: u64, size: u64, mtim_ns: u64) -> Self {
        Self::new(FileType::RegularFile, ino, size, mtim_ns)
    }

    /// A folder numbered `ino`, whose times are all `mtim_ns`.
    pub fn directory(ino: u64, mtim_ns: u64) -> Self {
        Self::new(FileType::Directory, ino, 0, mtim_ns)
    }

    /// A symbolic link numbered `ino`, whose target is `size` bytes long, and whose times are
    /// all `mtim_ns`.
    pub fn symlink(ino: u64, size: u64, mtim_ns: u64) -> Self {
        Self::new(FileType::SymbolicLink, ino, size, mtim_ns)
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

/// One entry of a folder, as a provider lists it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct DirEntry {
    /// The entry's name, with no `/` in it.
    pub name: String,
    pub file_type: FileType,
    /// The entry's file number, as its details give it.
    pub ino: u64,
}

impl DirEntry {
    /// The entry `name`, of the kind `file_type`, numbered `ino`.
    pub fn new(name: impl Into<String>, file_type: FileType, ino: u64) -> Self {
        Self {
            name: name.into(),
            file_type,
            ino,
        }
    }
}

/// One page of a folder's entries, as a provider answers a request to list a folder.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct DirPage {
    pub entries: Vec<DirEntry>,
    /// Where the next page starts, which the provider is asked for with the next request, or
    /// `None` after the last page. Its words are the provider's own.
    pub next_cursor: Option<String>,
}

impl DirPage {
    /// A page of `entries`, and where the next one starts, or `None` after the last.
    pub fn new(entries: Vec<DirEntry>, next_cursor: Option<String>) -> Self {
        Self {
            entries,
            next_cursor,
        }
    }
}

/// A file call the caller's code answered wrongly, or an open of a zip mount's file that found no
/// room to hold it, as a run's file record keeps it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct FileFault {
    /// The call, such as `open` or `read_at`.
    pub method: String,
    /// The path in the sandbox.
    pub path: String,
    /// The reason, cut to its first 200 characters.
    pub error: String,
}

/// A write that did not reach its folder, as a run's file record keeps it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct RefusedWrite {
    /// The path in the sandbox of the mount or grant it was for.
    pub mount: String,
    /// The call, such as `write` or `rename`.
    pub method: String,
    /// The paths in the sandbox it was for.
    pub paths: Vec<String>,
    pub errno: Errno,
    /// Where it was refused.
    pub at: RefusedAt,
    /// Why it was refused.
    pub cause: RefusedCause,
}

/// What a run's file calls did: how many of each call, the calls the caller's code answered
/// wrongly, and the writes that did not reach their folder. A session's turn has a record of
/// its own.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct FileRecord {
    /// How many calls the program made to its root, its grants, and its mounts, by the name of
    /// each call. The calls to its own files are not counted.
    pub calls: BTreeMap<String, u64>,
    /// The first 1,000 faults.
    pub faults: Vec<FileFault>,
    /// The first 1,000 refused writes.
    pub refused: Vec<RefusedWrite>,
    /// Every refused write, past the first 1,000 too.
    pub refused_total: u64,
}

// The engine alone records into a run's record; a caller only reads it.
impl FileRecord {
    pub(crate) fn record_call(&mut self, method: &str) {
        *self.calls.entry(method.to_string()).or_insert(0) += 1;
    }

    pub(crate) fn record_fault(&mut self, method: &str, path: &str, error: impl Into<String>) {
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

    pub(crate) fn record_refused(
        &mut self,
        mount: &str,
        method: &str,
        paths: Vec<String>,
        errno: Errno,
        at: RefusedAt,
        cause: RefusedCause,
    ) {
        self.refused_total += 1;
        if self.refused.len() < MAX_RECORDED_REFUSALS {
            self.refused.push(RefusedWrite {
                mount: mount.to_string(),
                method: method.to_string(),
                paths,
                errno,
                at,
                cause,
            });
        }
    }
}

/// Add to `record` the faults and the refused writes of `later`, a record of what the program did
/// after it, within the limits one record has. The calls are not added: a limit on file calls
/// counts a turn's own.
pub fn append_failures(record: &mut FileRecord, later: FileRecord) {
    let faults = MAX_RECORDED_FAULTS.saturating_sub(record.faults.len());
    record.faults.extend(later.faults.into_iter().take(faults));
    let refused = MAX_RECORDED_REFUSALS.saturating_sub(record.refused.len());
    record
        .refused
        .extend(later.refused.into_iter().take(refused));
    record.refused_total += later.refused_total;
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
                RefusedAt::Close,
                RefusedCause::Denied,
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

#[cfg(test)]
mod errno_tests {
    use super::*;

    #[test]
    fn no_open_file_to_spare_has_a_number_of_its_own() {
        let of = |code| Errno::from_io_error(&std::io::Error::from_raw_os_error(code));
        #[cfg(unix)]
        assert_eq!(
            [of(libc::EMFILE), of(libc::ENFILE)],
            [Errno::Mfile, Errno::Nfile]
        );
        #[cfg(windows)]
        assert_eq!(of(4), Errno::Mfile);
    }
}
