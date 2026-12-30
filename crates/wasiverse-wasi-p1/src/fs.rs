#![forbid(unsafe_code)]
//! 18-operation handle-based filesystem protocol, host yield bridge, and the staging budget.

use crate::types::{DirPage, Errno, FileStat};
use serde::{Deserialize, Serialize};
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use thiserror::Error;

/// Unique identifier for a mount attached to a guest call.
pub type MountId = u32;

/// Opaque handle identifier allocated by a `HandleFs` backend or host provider.
pub type FsHandle = u64;

/// Whether an open asks to read, to write, or both.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub enum AccessMode {
    ReadOnly,
    WriteOnly,
    ReadWrite,
}

impl AccessMode {
    /// Whether the open may read.
    pub const fn allows_read(self) -> bool {
        matches!(self, Self::ReadOnly | Self::ReadWrite)
    }

    /// Whether the open may write.
    pub const fn allows_write(self) -> bool {
        matches!(self, Self::WriteOnly | Self::ReadWrite)
    }
}

/// What an open asks for beyond reading and writing.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct OpenFlags {
    /// Make the file when it is not there.
    pub create: bool,
    /// With `create`, fail when the file is already there.
    pub exclusive: bool,
    /// Empty the file as it opens.
    pub truncate: bool,
}

/// How the program asked an open file to be written: at its end, without waiting, and whether a
/// write is synced before it returns.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct FdFlags {
    pub append: bool,
    pub dsync: bool,
    pub nonblock: bool,
    pub rsync: bool,
    pub sync: bool,
}

/// Where a write puts its bytes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub enum WriteTarget {
    /// Write at an explicit byte offset.
    At(u64),
    /// Append atomically to the current end of the file.
    Append,
}

/// What a request to set a file's times asks for each time.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub enum TimeSpec {
    /// Leave this time as it is.
    Omit,
    /// Set it to the present.
    Now,
    /// Set it to this many nanoseconds since 1970.
    TimestampNs(u64),
}

/// A provider's answer to an open: the number the later requests name the open file by, and
/// the file's details.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct OpenedHandle {
    /// The provider's own number for the open file.
    pub handle: FsHandle,
    pub stat: FileStat,
}

impl OpenedHandle {
    /// The open file the provider numbers `handle`, with its details.
    pub fn new(handle: FsHandle, stat: FileStat) -> Self {
        Self { handle, stat }
    }
}

/// A file request's failure: the errno the program is answered with, and the reason. A fault is
/// an answer the caller's code got wrong, which the run's file record keeps with its reason;
/// any other failure is the program's to handle.
#[derive(Debug, Clone, PartialEq, Eq, Error, Serialize, Deserialize)]
#[error("{errno:?}: {message}")]
#[non_exhaustive]
pub struct FsError {
    pub errno: Errno,
    pub message: String,
    pub is_fault: bool,
}

impl FsError {
    /// A failure the program handles, such as a file that is not there.
    pub fn errno(errno: Errno) -> Self {
        Self {
            errno,
            message: format!("{errno:?}"),
            is_fault: false,
        }
    }

    /// A fault of the caller's code: the program gets `errno`, and the record keeps `message`.
    pub fn fault(errno: Errno, message: impl Into<String>) -> Self {
        Self {
            errno,
            message: message.into(),
            is_fault: true,
        }
    }
}

impl From<Errno> for FsError {
    fn from(errno: Errno) -> Self {
        Self::errno(errno)
    }
}

/// Synchronous 18-operation handle-based filesystem trait for inline Rust mounts.
///
/// Operations split into 9 handle ops, 5 path ops, and 4 optional capability ops whose default
/// implementations return `ENOTSUP`.
pub trait HandleFs: Send + Sync {
    // --- 9 handle operations ---
    #[allow(clippy::too_many_arguments)]
    fn open(
        &self,
        path: &str,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Result<OpenedHandle, FsError>;

    fn read_at(&self, handle: FsHandle, offset: u64, max_bytes: usize) -> Result<Vec<u8>, FsError>;

    fn write(&self, handle: FsHandle, target: WriteTarget, data: &[u8]) -> Result<u64, FsError>;

    /// Where the last append through `handle` ended in the file, for a mount that knows. Another
    /// writer can have added bytes since, so the file's size does not tell.
    #[doc(hidden)]
    fn append_end(&self, _handle: FsHandle) -> Option<u64> {
        None
    }

    fn set_size(&self, handle: FsHandle, size: u64) -> Result<(), FsError>;

    fn set_flags(&self, handle: FsHandle, fd_flags: FdFlags) -> Result<(), FsError>;

    fn stat_handle(&self, handle: FsHandle) -> Result<FileStat, FsError>;

    fn sync(&self, handle: FsHandle, data_only: bool) -> Result<(), FsError>;

    fn close(&self, handle: FsHandle, commit: bool) -> Result<(), FsError>;

    fn readdir_page(
        &self,
        handle: FsHandle,
        cursor: Option<&str>,
        max_entries: usize,
    ) -> Result<DirPage, FsError>;

    // --- 5 path operations ---
    fn stat_path(&self, path: &str, follow_symlinks: bool) -> Result<FileStat, FsError>;

    fn mkdir(&self, path: &str) -> Result<(), FsError>;

    fn unlink(&self, path: &str) -> Result<(), FsError>;

    fn rmdir(&self, path: &str) -> Result<(), FsError>;

    fn rename(&self, old_path: &str, new_path: &str) -> Result<(), FsError>;

    // --- 4 optional capability operations (default ENOTSUP) ---
    fn set_times(
        &self,
        _path: Option<&str>,
        _handle: Option<FsHandle>,
        _follow_symlinks: bool,
        _atim: TimeSpec,
        _mtim: TimeSpec,
    ) -> Result<(), FsError> {
        Err(FsError::errno(Errno::NotSup))
    }

    fn readlink(&self, _path: &str) -> Result<String, FsError> {
        Err(FsError::errno(Errno::NotSup))
    }

    fn symlink(&self, _target: &str, _link_path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::NotSup))
    }

    fn link(
        &self,
        _old_path: &str,
        _new_path: &str,
        _follow_symlinks: bool,
    ) -> Result<(), FsError> {
        Err(FsError::errno(Errno::NotSup))
    }
}

/// A file operation the program asked of a mount the caller serves. Each names the mount by the
/// engine's own number for it, and an open file by the number the provider gave it at the open.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub enum FsRequest {
    /// Open `path`. `folder_only` asks for a folder, as `O_DIRECTORY` or a last `/` does, and
    /// `follow_symlinks` whether a link at its end is followed.
    #[non_exhaustive]
    Open {
        mount_id: MountId,
        path: String,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    },
    /// Read at most `max_bytes` of an open file, from `offset`.
    #[non_exhaustive]
    ReadAt {
        mount_id: MountId,
        handle: FsHandle,
        offset: u64,
        max_bytes: usize,
    },
    /// Write `data` to an open file, where `target` says.
    #[non_exhaustive]
    Write {
        mount_id: MountId,
        handle: FsHandle,
        target: WriteTarget,
        data: Vec<u8>,
    },
    /// Make an open file `size` bytes long.
    #[non_exhaustive]
    SetSize {
        mount_id: MountId,
        handle: FsHandle,
        size: u64,
    },
    /// Change how an open file is written.
    #[non_exhaustive]
    SetFlags {
        mount_id: MountId,
        handle: FsHandle,
        fd_flags: FdFlags,
    },
    /// The details of an open file.
    #[non_exhaustive]
    StatHandle { mount_id: MountId, handle: FsHandle },
    /// Make an open file's writes last; with `data_only`, its bytes alone.
    #[non_exhaustive]
    Sync {
        mount_id: MountId,
        handle: FsHandle,
        data_only: bool,
    },
    /// Close an open file. `commit` is whether its writes are kept. A close the end of the run
    /// or the session makes is the same request as the program's own, since a provider does the
    /// same for both. It keeps the writes or drops them, as `commit` says.
    #[non_exhaustive]
    Close {
        mount_id: MountId,
        handle: FsHandle,
        commit: bool,
    },
    /// List an open folder: at most `max_entries`, from `cursor`, the last page's `next_cursor`.
    #[non_exhaustive]
    ReaddirPage {
        mount_id: MountId,
        handle: FsHandle,
        cursor: Option<String>,
        max_entries: usize,
    },
    /// The details of `path`.
    #[non_exhaustive]
    StatPath {
        mount_id: MountId,
        path: String,
        follow_symlinks: bool,
    },
    /// Make the folder `path`.
    #[non_exhaustive]
    Mkdir { mount_id: MountId, path: String },
    /// Remove the file `path`.
    #[non_exhaustive]
    Remove { mount_id: MountId, path: String },
    /// Remove the empty folder `path`.
    #[non_exhaustive]
    Rmdir { mount_id: MountId, path: String },
    /// Move `old_path` to `new_path`.
    #[non_exhaustive]
    Rename {
        mount_id: MountId,
        old_path: String,
        new_path: String,
    },
    /// Set the times of `path`, or of an open file.
    #[non_exhaustive]
    SetTimes {
        mount_id: MountId,
        path: Option<String>,
        handle: Option<FsHandle>,
        follow_symlinks: bool,
        atim: TimeSpec,
        mtim: TimeSpec,
    },
    /// The target of the link `path`.
    #[non_exhaustive]
    Readlink { mount_id: MountId, path: String },
    /// Make a link at `link_path` to `target`.
    #[non_exhaustive]
    Symlink {
        mount_id: MountId,
        target: String,
        link_path: String,
    },
    /// Give the file `old_path` the name `new_path` as well.
    #[non_exhaustive]
    Link {
        mount_id: MountId,
        old_path: String,
        new_path: String,
        follow_symlinks: bool,
    },
}

// Each kind of request has a constructor, so a caller can hand its own provider a request in a
// test, as the engine would. A field added to a variant later gets a default here, or a
// constructor beside this one takes it, so a caller's call keeps compiling.
impl FsRequest {
    /// Open `path` on the mount `mount_id`. `folder_only` asks for a folder, `follow_symlinks`
    /// whether a link at the path's end is followed, `open_flags` what the open asks beyond
    /// reading and writing, `access` whether it reads, writes, or both, and `fd_flags` how the
    /// open file is written. An empty `path` names the mount's root, which the engine opens as
    /// a folder, to read.
    pub fn open(
        mount_id: MountId,
        path: impl Into<String>,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Self {
        Self::Open {
            mount_id,
            path: path.into(),
            folder_only,
            follow_symlinks,
            open_flags,
            access,
            fd_flags,
        }
    }

    /// Read at most `max_bytes` of the open file `handle` on the mount `mount_id`, from
    /// `offset`.
    pub fn read_at(mount_id: MountId, handle: FsHandle, offset: u64, max_bytes: usize) -> Self {
        Self::ReadAt {
            mount_id,
            handle,
            offset,
            max_bytes,
        }
    }

    /// Write `data` to the open file `handle` on the mount `mount_id`, where `target` says.
    pub fn write(
        mount_id: MountId,
        handle: FsHandle,
        target: WriteTarget,
        data: impl Into<Vec<u8>>,
    ) -> Self {
        Self::Write {
            mount_id,
            handle,
            target,
            data: data.into(),
        }
    }

    /// Make the open file `handle` on the mount `mount_id` `size` bytes long.
    pub fn set_size(mount_id: MountId, handle: FsHandle, size: u64) -> Self {
        Self::SetSize {
            mount_id,
            handle,
            size,
        }
    }

    /// Write the open file `handle` on the mount `mount_id` as `fd_flags` says from now on.
    pub fn set_flags(mount_id: MountId, handle: FsHandle, fd_flags: FdFlags) -> Self {
        Self::SetFlags {
            mount_id,
            handle,
            fd_flags,
        }
    }

    /// The details of the open file `handle` on the mount `mount_id`.
    pub fn stat_handle(mount_id: MountId, handle: FsHandle) -> Self {
        Self::StatHandle { mount_id, handle }
    }

    /// Make the writes of the open file `handle` on the mount `mount_id` last; with
    /// `data_only`, its bytes alone.
    pub fn sync(mount_id: MountId, handle: FsHandle, data_only: bool) -> Self {
        Self::Sync {
            mount_id,
            handle,
            data_only,
        }
    }

    /// Close the open file `handle` on the mount `mount_id`. `commit` is whether its writes are
    /// kept.
    pub fn close(mount_id: MountId, handle: FsHandle, commit: bool) -> Self {
        Self::Close {
            mount_id,
            handle,
            commit,
        }
    }

    /// List the open folder `handle` on the mount `mount_id`: at most `max_entries`, from
    /// `cursor`, the last page's `next_cursor`, or from the start with `None`.
    pub fn readdir_page(
        mount_id: MountId,
        handle: FsHandle,
        cursor: Option<String>,
        max_entries: usize,
    ) -> Self {
        Self::ReaddirPage {
            mount_id,
            handle,
            cursor,
            max_entries,
        }
    }

    /// The details of `path` on the mount `mount_id`. `follow_symlinks` is whether a link at
    /// the path's end is followed.
    pub fn stat_path(mount_id: MountId, path: impl Into<String>, follow_symlinks: bool) -> Self {
        Self::StatPath {
            mount_id,
            path: path.into(),
            follow_symlinks,
        }
    }

    /// Make the folder `path` on the mount `mount_id`.
    pub fn mkdir(mount_id: MountId, path: impl Into<String>) -> Self {
        Self::Mkdir {
            mount_id,
            path: path.into(),
        }
    }

    /// Remove the file `path` on the mount `mount_id`.
    pub fn remove(mount_id: MountId, path: impl Into<String>) -> Self {
        Self::Remove {
            mount_id,
            path: path.into(),
        }
    }

    /// Remove the empty folder `path` on the mount `mount_id`.
    pub fn rmdir(mount_id: MountId, path: impl Into<String>) -> Self {
        Self::Rmdir {
            mount_id,
            path: path.into(),
        }
    }

    /// Move `old_path` to `new_path` on the mount `mount_id`.
    pub fn rename(
        mount_id: MountId,
        old_path: impl Into<String>,
        new_path: impl Into<String>,
    ) -> Self {
        Self::Rename {
            mount_id,
            old_path: old_path.into(),
            new_path: new_path.into(),
        }
    }

    /// Set the times of `path`, or of the open file `handle`, on the mount `mount_id`.
    /// `follow_symlinks` is whether a link at the path's end is followed, `atim` what the time
    /// it was last read becomes, and `mtim` what the time its bytes last changed becomes. The
    /// engine sends exactly one of `path` and `handle`. For the mount's root it sends an empty
    /// `path` and no handle.
    pub fn set_times(
        mount_id: MountId,
        path: Option<String>,
        handle: Option<FsHandle>,
        follow_symlinks: bool,
        atim: TimeSpec,
        mtim: TimeSpec,
    ) -> Self {
        Self::SetTimes {
            mount_id,
            path,
            handle,
            follow_symlinks,
            atim,
            mtim,
        }
    }

    /// The target of the link `path` on the mount `mount_id`.
    pub fn readlink(mount_id: MountId, path: impl Into<String>) -> Self {
        Self::Readlink {
            mount_id,
            path: path.into(),
        }
    }

    /// Make a link at `link_path` on the mount `mount_id` to `target`.
    pub fn symlink(
        mount_id: MountId,
        target: impl Into<String>,
        link_path: impl Into<String>,
    ) -> Self {
        Self::Symlink {
            mount_id,
            target: target.into(),
            link_path: link_path.into(),
        }
    }

    /// Give the file `old_path` on the mount `mount_id` the name `new_path` as well.
    /// `follow_symlinks` is whether a link at `old_path`'s end is followed.
    pub fn link(
        mount_id: MountId,
        old_path: impl Into<String>,
        new_path: impl Into<String>,
        follow_symlinks: bool,
    ) -> Self {
        Self::Link {
            mount_id,
            old_path: old_path.into(),
            new_path: new_path.into(),
            follow_symlinks,
        }
    }

    /// The mount the request is for.
    pub fn mount_id(&self) -> u32 {
        match self {
            Self::Open { mount_id, .. }
            | Self::ReadAt { mount_id, .. }
            | Self::Write { mount_id, .. }
            | Self::SetSize { mount_id, .. }
            | Self::SetFlags { mount_id, .. }
            | Self::StatHandle { mount_id, .. }
            | Self::Sync { mount_id, .. }
            | Self::Close { mount_id, .. }
            | Self::ReaddirPage { mount_id, .. }
            | Self::StatPath { mount_id, .. }
            | Self::Mkdir { mount_id, .. }
            | Self::Remove { mount_id, .. }
            | Self::Rmdir { mount_id, .. }
            | Self::Rename { mount_id, .. }
            | Self::SetTimes { mount_id, .. }
            | Self::Readlink { mount_id, .. }
            | Self::Symlink { mount_id, .. }
            | Self::Link { mount_id, .. } => *mount_id,
        }
    }

    /// The operation's name, as a run's file record counts it.
    pub fn method_name(&self) -> &'static str {
        match self {
            Self::Open { .. } => "open",
            Self::ReadAt { .. } => "read_at",
            Self::Write { .. } => "write",
            Self::SetSize { .. } => "set_size",
            Self::SetFlags { .. } => "set_flags",
            Self::StatHandle { .. } => "stat_handle",
            Self::Sync { .. } => "sync",
            Self::Close { .. } => "close",
            Self::ReaddirPage { .. } => "readdir_page",
            Self::StatPath { .. } => "stat_path",
            Self::Mkdir { .. } => "mkdir",
            Self::Remove { .. } => "remove",
            Self::Rmdir { .. } => "rmdir",
            Self::Rename { .. } => "rename",
            Self::SetTimes { .. } => "set_times",
            Self::Readlink { .. } => "readlink",
            Self::Symlink { .. } => "symlink",
            Self::Link { .. } => "link",
        }
    }
}

/// A provider's answer to a file request that succeeded, of the kind the request asks for.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub enum FsReply {
    /// For an open.
    Opened(OpenedHandle),
    /// For a read: the bytes read, empty at the end of the file.
    Bytes(Vec<u8>),
    /// For a write: how many bytes were written.
    Written(u64),
    /// For a `stat` of a path or of an open file.
    Stat(FileStat),
    /// For a request to list a folder.
    DirPage(DirPage),
    /// For a request to read a link: its target.
    LinkTarget(String),
    /// For any other request.
    Unit,
}

/// Output stream identifier for streaming output flushes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum OutputStream {
    Stdout,
    Stderr,
}

/// Request yielded from WASI preview1 syscalls to an outer step-machine driver.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum WasiHostRequest {
    Fs(FsRequest),
    OutputFlush {
        stream: OutputStream,
        bytes: Vec<u8>,
    },
    Sleep {
        duration_ns: u64,
    },
    ClockTimeGet {
        clock_id: u32,
        precision: u64,
    },
    RandomGet {
        len: usize,
    },
}

/// Reply provided by an outer step-machine driver to resume a suspended WASI call.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum WasiHostReply {
    Fs(Result<FsReply, FsError>),
    OutputFlushed { broken_pipe: bool },
    Slept,
    ClockTime(Result<u64, Errno>),
    RandomBytes(Result<Vec<u8>, Errno>),
}

/// Trait implemented by the Wasmtime `Store` data to connect `wasiverse-wasi-p1` to any host.
pub trait WasiHostAccess: Send {
    fn wasi(&self) -> &crate::state::WasiState;
    fn wasi_mut(&mut self) -> &mut crate::state::WasiState;
    /// Record the store's remaining fuel immediately before suspending on a host yield.
    fn record_fuel_remaining(&self, _remaining: u64) {}
    fn yield_host(
        &self,
        req: WasiHostRequest,
    ) -> Pin<Box<dyn Future<Output = WasiHostReply> + Send>>;

    /// Check whether the enclosing run has been cancelled or reached its deadline right after a
    /// host wait completes. Returning an error aborts the syscall immediately before guest code
    /// can exit cleanly.
    fn check_interrupted(&self) -> wasmtime::Result<()> {
        Ok(())
    }

    /// How often the caller has given up what it was asked. A close given up while it waited
    /// never reached the mount, so it is sent again, keeping nothing.
    fn times_given_up(&self) -> u64 {
        0
    }
}

/// A count with a limit, which everything that holds a clone shares.
#[derive(Debug, Clone)]
struct Counted {
    limit: usize,
    used: Arc<AtomicUsize>,
}

impl Counted {
    fn new(limit: usize) -> Self {
        Self {
            limit,
            used: Arc::new(AtomicUsize::new(0)),
        }
    }

    fn change(&self, to: impl Fn(usize) -> Option<usize>) -> bool {
        self.used
            .try_update(Ordering::AcqRel, Ordering::Acquire, to)
            .is_ok()
    }

    fn try_reserve(&self, bytes: usize) -> bool {
        bytes == 0 || self.change(|used| used.checked_add(bytes).filter(|&next| next <= self.limit))
    }

    fn release(&self, bytes: usize) {
        self.change(|used| Some(used.saturating_sub(bytes)));
    }

    fn force_add(&self, bytes: usize) {
        self.change(|used| Some(used.saturating_add(bytes)));
    }
}

/// What the mounts of a run or a session that are held in memory may hold together: the bytes
/// of their files, and apart from those the names a program makes in them.
#[derive(Debug, Clone)]
pub struct StagedByteBudget {
    bytes: Counted,
    names: Counted,
}

/// What a name costs beyond its own bytes: its place in its folder and the record of its file.
const NAME_COST: usize = 256;
/// What names may take under any limit on bytes. A limit too small for a file's bytes still
/// lets a program make its folders and empty files.
const LEAST_NAME_ROOM: usize = 16 * 1024 * 1024;

impl StagedByteBudget {
    pub fn new(limit: usize) -> Self {
        Self {
            bytes: Counted::new(limit),
            names: Counted::new(limit.max(LEAST_NAME_ROOM)),
        }
    }

    pub fn limit(&self) -> usize {
        self.bytes.limit
    }

    pub fn used(&self) -> usize {
        self.bytes.used.load(Ordering::Acquire)
    }

    pub fn remaining(&self) -> usize {
        self.limit().saturating_sub(self.used())
    }

    /// Reserve `bytes` against the shared budget, returning `false` if doing so would exceed `limit`.
    pub fn try_reserve(&self, bytes: usize) -> bool {
        self.bytes.try_reserve(bytes)
    }

    /// Release `bytes` back to the shared budget.
    pub fn release(&self, bytes: usize) {
        self.bytes.release(bytes);
    }

    /// Reserve bytes unconditionally (used only for caller-supplied initial fixtures).
    pub(crate) fn force_add(&self, bytes: usize) {
        self.bytes.force_add(bytes);
    }

    /// Take room for a name of `len` bytes that a program makes, and for `text` bytes kept with
    /// it, as a link keeps its target. The names a mount starts with take none.
    pub(crate) fn reserve_name(&self, len: usize, text: usize) -> Result<(), Errno> {
        match self.names.try_reserve(NAME_COST + len + text) {
            true => Ok(()),
            false => Err(Errno::NoSpc),
        }
    }

    /// Give back the room of a name of `len` bytes.
    pub(crate) fn release_name(&self, len: usize) {
        self.names.release(NAME_COST + len);
    }

    /// Give back the room of the text kept with a name that is gone.
    pub(crate) fn release_text(&self, text: usize) {
        self.names.release(text);
    }

    /// Change a name of `old` bytes for one of `new`.
    pub(crate) fn rename(&self, old: usize, new: usize) -> Result<(), Errno> {
        self.names.release(old.saturating_sub(new));
        match self.names.try_reserve(new.saturating_sub(old)) {
            true => Ok(()),
            false => Err(Errno::NoSpc),
        }
    }
}

/// Grow a staged `Vec<u8>` to `new_len` while keeping `buf.capacity()` strictly accounted for
/// inside `budget`. Returns `Errno::Fbig` before allocating if `new_len` would exceed `budget`.
pub(crate) fn grow_staged_vec(
    buf: &mut Vec<u8>,
    new_len: usize,
    budget: &StagedByteBudget,
) -> Result<(), FsError> {
    let old_cap = buf.capacity();
    if new_len <= old_cap {
        if new_len > buf.len() {
            buf.resize(new_len, 0);
        }
        return Ok(());
    }

    let min_extra = new_len - old_cap;
    let remaining = budget.remaining();
    if min_extra > remaining {
        return Err(FsError::errno(Errno::Fbig));
    }

    // Use amortized doubling while headroom permits, tightening to exact fit near the ceiling.
    let desired_cap = old_cap
        .saturating_mul(2)
        .max(new_len)
        .max(64)
        .min(old_cap.saturating_add(remaining))
        .max(new_len);
    let desired_extra = desired_cap - old_cap;
    let reserved = if budget.try_reserve(desired_extra) {
        desired_extra
    } else if budget.try_reserve(min_extra) {
        min_extra
    } else {
        return Err(FsError::errno(Errno::Fbig));
    };

    let target_cap = old_cap + reserved;
    let additional = target_cap.saturating_sub(buf.len());
    if buf.try_reserve_exact(additional).is_err() {
        budget.release(reserved);
        return Err(FsError::errno(Errno::NoMem));
    }
    buf.resize(new_len, 0);

    let actual_cap = buf.capacity();
    let expected_cap = old_cap + reserved;
    if actual_cap > expected_cap {
        budget.force_add(actual_cap - expected_cap);
    } else if actual_cap < expected_cap {
        budget.release(expected_cap - actual_cap);
    }
    Ok(())
}

/// Shrink a staged `Vec<u8>` to `new_len`, releasing freed capacity back to `budget`.
pub(crate) fn shrink_staged_vec(buf: &mut Vec<u8>, new_len: usize, budget: &StagedByteBudget) {
    let old_cap = buf.capacity();
    if new_len == 0 {
        *buf = Vec::new();
    } else {
        buf.truncate(new_len);
        buf.shrink_to_fit();
    }
    let new_cap = buf.capacity();
    budget.release(old_cap.saturating_sub(new_cap));
}
