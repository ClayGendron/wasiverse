#![forbid(unsafe_code)]
//! 18-operation handle-based filesystem protocol, host yield bridge, and simple path adapter.

use crate::types::{DirEntry, DirPage, Errno, FileStat, FileType};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use thiserror::Error;

/// Unique identifier for a mount attached to a guest call.
pub type MountId = u32;

/// Opaque handle identifier allocated by a `HandleFs` backend or host provider.
pub type FsHandle = u64;

/// Whether an open asks to read, to write, or both.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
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
pub struct OpenFlags {
    /// Make the file when it is not there.
    pub create: bool,
    /// The path must be a folder.
    pub directory: bool,
    /// With `create`, fail when the file is already there.
    pub exclusive: bool,
    /// Empty the file as it opens.
    pub truncate: bool,
}

/// How the program asked an open file to be written: at its end, without waiting, and whether a
/// write is synced before it returns.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct FdFlags {
    pub append: bool,
    pub dsync: bool,
    pub nonblock: bool,
    pub rsync: bool,
    pub sync: bool,
}

/// Where a write puts its bytes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum WriteTarget {
    /// Write at an explicit byte offset.
    At(u64),
    /// Append atomically to the current end of the file.
    Append,
}

/// What a request to set a file's times asks for each time.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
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
pub struct OpenedHandle {
    /// The provider's own number for the open file.
    pub handle: FsHandle,
    pub stat: FileStat,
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
    /// Open `path`. `folder_only` asks for a folder, and `follow_symlinks` whether a link at
    /// its end is followed.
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
    ReadAt {
        mount_id: MountId,
        handle: FsHandle,
        offset: u64,
        max_bytes: usize,
    },
    /// Write `data` to an open file, where `target` says.
    Write {
        mount_id: MountId,
        handle: FsHandle,
        target: WriteTarget,
        data: Vec<u8>,
    },
    /// Make an open file `size` bytes long.
    SetSize {
        mount_id: MountId,
        handle: FsHandle,
        size: u64,
    },
    /// Change how an open file is written.
    SetFlags {
        mount_id: MountId,
        handle: FsHandle,
        fd_flags: FdFlags,
    },
    /// The details of an open file.
    StatHandle { mount_id: MountId, handle: FsHandle },
    /// Make an open file's writes last; with `data_only`, its bytes alone.
    Sync {
        mount_id: MountId,
        handle: FsHandle,
        data_only: bool,
    },
    /// Close an open file. `commit` is whether its writes are kept. A close the end of the run
    /// or the session makes is the same request as the program's own, since a provider does the
    /// same for both. It keeps the writes or drops them, as `commit` says.
    Close {
        mount_id: MountId,
        handle: FsHandle,
        commit: bool,
    },
    /// List an open folder: at most `max_entries`, from `cursor`, the last page's `next_cursor`.
    ReaddirPage {
        mount_id: MountId,
        handle: FsHandle,
        cursor: Option<String>,
        max_entries: usize,
    },
    /// The details of `path`.
    StatPath {
        mount_id: MountId,
        path: String,
        follow_symlinks: bool,
    },
    /// Make the folder `path`.
    Mkdir { mount_id: MountId, path: String },
    /// Remove the file `path`.
    Remove { mount_id: MountId, path: String },
    /// Remove the empty folder `path`.
    Rmdir { mount_id: MountId, path: String },
    /// Move `old_path` to `new_path`.
    Rename {
        mount_id: MountId,
        old_path: String,
        new_path: String,
    },
    /// Set the times of `path`, or of an open file.
    SetTimes {
        mount_id: MountId,
        path: Option<String>,
        handle: Option<FsHandle>,
        follow_symlinks: bool,
        atim: TimeSpec,
        mtim: TimeSpec,
    },
    /// The target of the link `path`.
    Readlink { mount_id: MountId, path: String },
    /// Make a link at `link_path` to `target`.
    Symlink {
        mount_id: MountId,
        target: String,
        link_path: String,
    },
    /// Give the file `old_path` the name `new_path` as well.
    Link {
        mount_id: MountId,
        old_path: String,
        new_path: String,
        follow_symlinks: bool,
    },
}

impl FsRequest {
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
}

/// Run-wide shared byte budget enforcing a hard ceiling on live in-memory staged buffers
/// across all virtual filesystems, ZIP decompression buffers, and host path adapters.
#[derive(Debug, Clone)]
pub struct StagedByteBudget {
    limit: usize,
    used: Arc<AtomicUsize>,
}

impl StagedByteBudget {
    pub fn new(limit: usize) -> Self {
        Self {
            limit,
            used: Arc::new(AtomicUsize::new(0)),
        }
    }

    pub fn limit(&self) -> usize {
        self.limit
    }

    pub fn used(&self) -> usize {
        self.used.load(Ordering::Acquire)
    }

    pub fn remaining(&self) -> usize {
        self.limit.saturating_sub(self.used())
    }

    /// Reserve `bytes` against the shared budget, returning `false` if doing so would exceed `limit`.
    pub fn try_reserve(&self, bytes: usize) -> bool {
        if bytes == 0 {
            return true;
        }
        let mut cur = self.used.load(Ordering::Acquire);
        loop {
            let Some(next) = cur.checked_add(bytes) else {
                return false;
            };
            if next > self.limit {
                return false;
            }
            match self
                .used
                .compare_exchange_weak(cur, next, Ordering::AcqRel, Ordering::Acquire)
            {
                Ok(_) => return true,
                Err(actual) => cur = actual,
            }
        }
    }

    /// Release `bytes` back to the shared budget.
    pub fn release(&self, bytes: usize) {
        if bytes == 0 {
            return;
        }
        let mut cur = self.used.load(Ordering::Acquire);
        loop {
            let next = cur.saturating_sub(bytes);
            match self
                .used
                .compare_exchange_weak(cur, next, Ordering::AcqRel, Ordering::Acquire)
            {
                Ok(_) => return,
                Err(actual) => cur = actual,
            }
        }
    }

    /// Reserve bytes unconditionally (used only for caller-supplied initial fixtures).
    pub(crate) fn force_add(&self, bytes: usize) {
        if bytes == 0 {
            return;
        }
        let mut cur = self.used.load(Ordering::Acquire);
        loop {
            let next = cur.saturating_add(bytes);
            match self
                .used
                .compare_exchange_weak(cur, next, Ordering::AcqRel, Ordering::Acquire)
            {
                Ok(_) => return,
                Err(actual) => cur = actual,
            }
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

/// Simple 3-method read-only path provider trait for standalone ergonomics.
pub trait SimplePathFs: Send + Sync {
    fn stat(&self, path: &str) -> Result<FileStat, FsError>;
    fn list(&self, path: &str) -> Result<Vec<(String, FileType)>, FsError>;
    fn read(&self, path: &str) -> Result<Vec<u8>, FsError>;

    fn write(&self, _path: &str, _data: &[u8]) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }
    fn mkdir(&self, _path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }
    fn remove(&self, _path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }
    fn rmdir(&self, _path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }
    fn rename(&self, _src: &str, _dst: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }
}

#[derive(Debug)]
struct AdaptedHandle {
    path: String,
    is_dir: bool,
    writable: bool,
    append: bool,
    dirty: bool,
    buffer: Vec<u8>,
    stat: FileStat,
}

/// Adapts a simple 3-method RO / 8-method RW `SimplePathFs` onto the 18-op `HandleFs` protocol.
pub struct PathFsAdapter<P: SimplePathFs> {
    provider: P,
    writable: bool,
    budget: StagedByteBudget,
    inner: Mutex<AdapterState>,
}

#[derive(Default)]
struct AdapterState {
    next_handle: FsHandle,
    handles: BTreeMap<FsHandle, AdaptedHandle>,
}

impl<P: SimplePathFs> Drop for PathFsAdapter<P> {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.inner.lock() {
            for (_, h) in std::mem::take(&mut guard.handles) {
                self.budget.release(h.buffer.capacity());
            }
        }
    }
}

impl<P: SimplePathFs> PathFsAdapter<P> {
    pub fn new(provider: P, writable: bool, max_staged_bytes: usize) -> Self {
        Self::with_budget(provider, writable, StagedByteBudget::new(max_staged_bytes))
    }

    pub fn with_budget(provider: P, writable: bool, budget: StagedByteBudget) -> Self {
        Self {
            provider,
            writable,
            budget,
            inner: Mutex::new(AdapterState {
                next_handle: 1,
                handles: BTreeMap::new(),
            }),
        }
    }

    pub fn into_arc(self) -> Arc<dyn HandleFs>
    where
        P: 'static,
    {
        Arc::new(self)
    }

    fn path_ino(path: &str) -> u64 {
        let mut h: u64 = 0xcbf29ce484222325;
        for b in path.bytes() {
            h ^= u64::from(b);
            h = h.wrapping_mul(0x100000001b3);
        }
        if h == 0 { 1 } else { h }
    }
}

impl<P: SimplePathFs> HandleFs for PathFsAdapter<P> {
    fn open(
        &self,
        path: &str,
        folder_only: bool,
        _follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Result<OpenedHandle, FsError> {
        let needs_write =
            access.allows_write() || open_flags.create || open_flags.truncate || fd_flags.append;
        if needs_write && !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }

        let existing = match self.provider.stat(path) {
            Ok(st) => Some(st),
            Err(e) if e.errno == Errno::NoEnt => None,
            Err(e) => return Err(e),
        };

        let (is_dir, stat, buffer, dirty) = match existing {
            Some(st) => {
                if open_flags.create && open_flags.exclusive {
                    return Err(FsError::errno(Errno::Exist));
                }
                if st.file_type == FileType::Directory {
                    if needs_write {
                        return Err(FsError::errno(Errno::IsDir));
                    }
                    (true, st, Vec::new(), false)
                } else {
                    if folder_only || open_flags.directory {
                        return Err(FsError::errno(Errno::NotDir));
                    }
                    if open_flags.truncate {
                        let mut new_st = st;
                        new_st.size = 0;
                        (false, new_st, Vec::new(), true)
                    } else if access.allows_read() || needs_write {
                        if st.size > self.budget.remaining() as u64 {
                            return Err(FsError::errno(Errno::Fbig));
                        }
                        let mut data = self.provider.read(path)?;
                        data.shrink_to_fit();
                        let mut new_st = st;
                        new_st.size = data.len() as u64;
                        (false, new_st, data, false)
                    } else {
                        (false, st, Vec::new(), false)
                    }
                }
            }
            None => {
                if !open_flags.create || folder_only || open_flags.directory {
                    return Err(FsError::errno(Errno::NoEnt));
                }
                let st = FileStat::regular(Self::path_ino(path), 0, 0);
                // Persist empty file immediately on exclusive create so O_CREAT|O_EXCL is observable.
                if open_flags.exclusive {
                    self.provider.write(path, &[])?;
                }
                (false, st, Vec::new(), true)
            }
        };

        let cap = buffer.capacity();
        if !self.budget.try_reserve(cap) {
            return Err(FsError::errno(Errno::Fbig));
        }
        let mut guard = self.inner.lock().unwrap();
        let handle = guard.next_handle;
        guard.next_handle += 1;
        guard.handles.insert(
            handle,
            AdaptedHandle {
                path: path.to_string(),
                is_dir,
                writable: needs_write,
                append: fd_flags.append,
                dirty,
                buffer,
                stat: stat.clone(),
            },
        );
        Ok(OpenedHandle { handle, stat })
    }

    fn read_at(&self, handle: FsHandle, offset: u64, max_bytes: usize) -> Result<Vec<u8>, FsError> {
        let guard = self.inner.lock().unwrap();
        let entry = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        if entry.is_dir {
            return Err(FsError::errno(Errno::IsDir));
        }
        let Ok(off) = usize::try_from(offset) else {
            return Ok(Vec::new());
        };
        if off >= entry.buffer.len() {
            return Ok(Vec::new());
        }
        let end = off.saturating_add(max_bytes).min(entry.buffer.len());
        Ok(entry.buffer[off..end].to_vec())
    }

    fn write(&self, handle: FsHandle, target: WriteTarget, data: &[u8]) -> Result<u64, FsError> {
        let mut guard = self.inner.lock().unwrap();
        let entry = guard.handles.get_mut(&handle).ok_or(Errno::Badf)?;
        if entry.is_dir {
            return Err(FsError::errno(Errno::IsDir));
        }
        if !entry.writable {
            return Err(FsError::errno(Errno::Badf));
        }
        let start = match target {
            WriteTarget::Append => entry.buffer.len(),
            WriteTarget::At(_) if entry.append => entry.buffer.len(),
            WriteTarget::At(off) => usize::try_from(off).map_err(|_| Errno::Fbig)?,
        };
        let end = start.checked_add(data.len()).ok_or(Errno::Fbig)?;
        let new_len = end.max(entry.buffer.len());
        if new_len > entry.buffer.len() {
            grow_staged_vec(&mut entry.buffer, new_len, &self.budget)?;
        }
        entry.buffer[start..start + data.len()].copy_from_slice(data);
        entry.stat.size = entry.buffer.len() as u64;
        entry.dirty = true;
        Ok(data.len() as u64)
    }

    fn set_size(&self, handle: FsHandle, size: u64) -> Result<(), FsError> {
        let new_len = usize::try_from(size).map_err(|_| Errno::Fbig)?;
        let mut guard = self.inner.lock().unwrap();
        let entry = guard.handles.get_mut(&handle).ok_or(Errno::Badf)?;
        if entry.is_dir {
            return Err(FsError::errno(Errno::IsDir));
        }
        if !entry.writable {
            return Err(FsError::errno(Errno::Badf));
        }
        if new_len > entry.buffer.len() {
            grow_staged_vec(&mut entry.buffer, new_len, &self.budget)?;
        } else if new_len < entry.buffer.len() {
            shrink_staged_vec(&mut entry.buffer, new_len, &self.budget);
        }
        entry.stat.size = size;
        entry.dirty = true;
        Ok(())
    }

    fn set_flags(&self, handle: FsHandle, fd_flags: FdFlags) -> Result<(), FsError> {
        let mut guard = self.inner.lock().unwrap();
        let entry = guard.handles.get_mut(&handle).ok_or(Errno::Badf)?;
        entry.append = fd_flags.append;
        Ok(())
    }

    fn stat_handle(&self, handle: FsHandle) -> Result<FileStat, FsError> {
        let guard = self.inner.lock().unwrap();
        let entry = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        Ok(entry.stat.clone())
    }

    fn sync(&self, handle: FsHandle, _data_only: bool) -> Result<(), FsError> {
        let flush = {
            let guard = self.inner.lock().unwrap();
            let entry = guard.handles.get(&handle).ok_or(Errno::Badf)?;
            if entry.dirty && entry.writable {
                Some((entry.path.clone(), entry.buffer.clone()))
            } else {
                None
            }
        };
        if let Some((path, bytes)) = flush {
            self.provider.write(&path, &bytes)?;
            let mut guard = self.inner.lock().unwrap();
            if let Some(entry) = guard.handles.get_mut(&handle) {
                entry.dirty = false;
            }
        }
        Ok(())
    }

    fn close(&self, handle: FsHandle, commit: bool) -> Result<(), FsError> {
        let removed = {
            let mut guard = self.inner.lock().unwrap();
            guard.handles.remove(&handle).ok_or(Errno::Badf)?
        };
        let cap = removed.buffer.capacity();
        let res = if commit && removed.dirty && removed.writable {
            self.provider.write(&removed.path, &removed.buffer)
        } else {
            Ok(())
        };
        drop(removed);
        self.budget.release(cap);
        res
    }

    fn readdir_page(
        &self,
        handle: FsHandle,
        cursor: Option<&str>,
        max_entries: usize,
    ) -> Result<DirPage, FsError> {
        let path = {
            let guard = self.inner.lock().unwrap();
            let entry = guard.handles.get(&handle).ok_or(Errno::Badf)?;
            if !entry.is_dir {
                return Err(FsError::errno(Errno::NotDir));
            }
            entry.path.clone()
        };
        let mut listed = self.provider.list(&path)?;
        listed.sort_by(|a, b| a.0.cmp(&b.0));
        let start_idx = match cursor {
            None => 0,
            Some(c) => listed
                .iter()
                .position(|(name, _)| name.as_str() > c)
                .unwrap_or(listed.len()),
        };
        let take = max_entries.max(1);
        let slice = &listed[start_idx..listed.len().min(start_idx + take)];
        let next_cursor = if start_idx + slice.len() < listed.len() {
            slice.last().map(|(n, _)| n.clone())
        } else {
            None
        };
        let entries = slice
            .iter()
            .map(|(name, file_type)| {
                let full = if path.is_empty() {
                    name.clone()
                } else {
                    format!("{path}/{name}")
                };
                DirEntry {
                    name: name.clone(),
                    file_type: *file_type,
                    ino: Self::path_ino(&full),
                }
            })
            .collect();
        Ok(DirPage {
            entries,
            next_cursor,
        })
    }

    fn stat_path(&self, path: &str, _follow_symlinks: bool) -> Result<FileStat, FsError> {
        self.provider.stat(path)
    }

    fn mkdir(&self, path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        self.provider.mkdir(path)
    }

    fn unlink(&self, path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        self.provider.remove(path)
    }

    fn rmdir(&self, path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        self.provider.rmdir(path)
    }

    fn rename(&self, old_path: &str, new_path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        self.provider.rename(old_path, new_path)
    }
}
