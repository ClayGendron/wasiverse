#![forbid(unsafe_code)]
//! Unified WASI preview1 descriptor table, mount registry, directory pagination state, and I/O buffers.

use crate::determinism::{Determinism, DeterminismState};
use crate::fs::{FdFlags, FsError, FsHandle, FsReply, HandleFs, MountId, StagedByteBudget};
use crate::output::{DEFAULT_OUTPUT_BYTES, OutputBuffer, OutputKeep};
use crate::path::{compute_nested_mounts, normalize_guest_mount_path};
use crate::types::{
    DEFAULT_MAX_FILE_CALLS, DEFAULT_MAX_OPEN_FILES, DirEntry, Errno, FileRecord, WasiExit, rights,
};
use crate::words::{RefusedAt, RefusedCause};
use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::sync::Arc;

/// Default per-run byte cap for in-memory staging files (1 GiB).
pub const DEFAULT_MAX_STAGED_BYTES: usize = 1024 * 1024 * 1024;
/// The writes in a row a mount may answer with no byte taken before the answer is its fault.
const MAX_EMPTY_WRITES: u32 = 10;

/// Backend implementation backing a single mounted directory.
#[derive(Clone)]
pub enum MountBackend {
    /// Synchronous Rust filesystem executed inline without yielding the guest fiber.
    Inline(Arc<dyn HandleFs>),
    /// Host-driven filesystem served by yielding `WasiHostRequest::Fs` across the step machine.
    Host { mount_id: MountId },
}

impl fmt::Debug for MountBackend {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Inline(_) => f.write_str("MountBackend::Inline(..)"),
            Self::Host { mount_id } => f
                .debug_struct("MountBackend::Host")
                .field("mount_id", mount_id)
                .finish(),
        }
    }
}

/// Specification of one directory mount exposed to the guest as a WASI preopen.
#[derive(Clone, Debug)]
pub struct MountSpec {
    pub guest_path: String,
    pub writable: bool,
    pub backend: MountBackend,
    /// Whether operations on this mount spend the per-run `max_file_calls` budget.
    /// Set to `false` for built-in read-only runtime mounts (stdlib, `/dev`, read-only home).
    pub count_calls: bool,
}

impl MountSpec {
    /// Construct a user-facing mount whose operations count against `max_file_calls`.
    pub fn new(guest_path: impl Into<String>, writable: bool, backend: MountBackend) -> Self {
        Self {
            guest_path: guest_path.into(),
            writable,
            backend,
            count_calls: true,
        }
    }

    /// Construct a read-only built-in runtime mount excluded from `max_file_calls`.
    pub fn builtin(guest_path: impl Into<String>, backend: MountBackend) -> Self {
        Self {
            guest_path: guest_path.into(),
            writable: false,
            backend,
            count_calls: false,
        }
    }
}

/// Complete WASI preview1 configuration for one guest store.
#[derive(Clone, Debug)]
pub struct WasiConfig {
    pub args: Vec<String>,
    pub env: BTreeMap<String, String>,
    pub stdin: Vec<u8>,
    pub stdout_limit: Option<usize>,
    pub stderr_limit: Option<usize>,
    pub output_keep: OutputKeep,
    pub stream_output: bool,
    pub max_open_files: Option<usize>,
    pub max_file_calls: Option<u64>,
    pub max_staged_bytes: usize,
    pub determinism: Determinism,
    pub mounts: Vec<MountSpec>,
}

impl Default for WasiConfig {
    fn default() -> Self {
        Self {
            args: Vec::new(),
            env: BTreeMap::new(),
            stdin: Vec::new(),
            stdout_limit: Some(DEFAULT_OUTPUT_BYTES),
            stderr_limit: Some(DEFAULT_OUTPUT_BYTES),
            output_keep: OutputKeep::Head,
            stream_output: false,
            max_open_files: Some(DEFAULT_MAX_OPEN_FILES),
            max_file_calls: Some(DEFAULT_MAX_FILE_CALLS),
            max_staged_bytes: DEFAULT_MAX_STAGED_BYTES,
            determinism: Determinism::default(),
            mounts: Vec::new(),
        }
    }
}

/// Summary of an open non-stdio, non-preopen descriptor held by the guest.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenHandleInfo {
    pub fd: u32,
    pub mount_id: MountId,
    pub handle: FsHandle,
    pub is_inline: bool,
}

pub(crate) struct MountEntry {
    pub mount_id: MountId,
    pub guest_path: String,
    pub writable: bool,
    pub count_calls: bool,
    pub backend: MountBackend,
    pub nested_mounts: Vec<String>,
}

impl MountEntry {
    pub fn is_inline(&self) -> bool {
        matches!(self.backend, MountBackend::Inline(_))
    }
}

/// Per-directory pagination cache mapping WASI `u64` cookies (`0 -> "."`, `1 -> ".."`,
/// `2.. -> real entries`) onto opaque provider cursors.
#[derive(Debug, Clone)]
pub(crate) struct DirStreamState {
    /// Maps starting cookie of a real-entry page (>= 2) to the cursor that fetches that page.
    cookie_to_cursor: BTreeMap<u64, Option<String>>,
    /// Starting cookie of `cached_entries`.
    cached_start_cookie: u64,
    /// Currently cached page (or full sorted listing) of real directory entries.
    cached_entries: Vec<DirEntry>,
    /// First cookie at or past end-of-directory, once known.
    eof_cookie: Option<u64>,
}

impl Default for DirStreamState {
    fn default() -> Self {
        Self::new()
    }
}

impl DirStreamState {
    pub fn new() -> Self {
        let mut cookie_to_cursor = BTreeMap::new();
        cookie_to_cursor.insert(2, None);
        Self {
            cookie_to_cursor,
            cached_start_cookie: 2,
            cached_entries: Vec::new(),
            eof_cookie: None,
        }
    }

    /// Reset cached directory pagination when rewinding to cookie 0.
    pub fn reset(&mut self) {
        self.cookie_to_cursor.clear();
        self.cookie_to_cursor.insert(2, None);
        self.cached_start_cookie = 2;
        self.cached_entries.clear();
        self.eof_cookie = None;
    }

    pub fn is_eof(&self, cookie: u64) -> bool {
        self.eof_cookie.is_some_and(|eof| cookie >= eof)
    }

    pub fn cached_entry(&self, cookie: u64) -> Option<&DirEntry> {
        if cookie < self.cached_start_cookie {
            return None;
        }
        let idx = usize::try_from(cookie - self.cached_start_cookie).ok()?;
        self.cached_entries.get(idx)
    }

    /// Return `(page_start_cookie, cursor)` for the page covering `cookie`, or `None` if past EOF.
    pub fn cursor_for_fetch(&self, cookie: u64) -> Option<(u64, Option<String>)> {
        if self.is_eof(cookie) || cookie < 2 {
            return None;
        }
        let (&start_cookie, cursor) = self.cookie_to_cursor.range(..=cookie).next_back()?;
        Some((start_cookie, cursor.clone()))
    }

    pub fn store_page(
        &mut self,
        start_cookie: u64,
        entries: Vec<DirEntry>,
        next_cursor: Option<String>,
    ) {
        let count = entries.len() as u64;
        let end_cookie = start_cookie.saturating_add(count);
        self.cached_start_cookie = start_cookie;
        self.cached_entries = entries;
        match next_cursor {
            Some(cursor) if count > 0 => {
                self.cookie_to_cursor.insert(end_cookie, Some(cursor));
            }
            _ => {
                self.eof_cookie = Some(end_cookie);
            }
        }
    }

    /// Replace the cache with a complete, fully sorted directory listing starting at cookie 2.
    pub fn store_complete_listing(&mut self, entries: Vec<DirEntry>) {
        let count = entries.len() as u64;
        self.cookie_to_cursor.clear();
        self.cookie_to_cursor.insert(2, None);
        self.cached_start_cookie = 2;
        self.cached_entries = entries;
        self.eof_cookie = Some(2u64.saturating_add(count));
    }
}

pub(crate) enum FdEntry {
    Stdin {
        rights_base: u64,
        rights_inheriting: u64,
        fd_flags: FdFlags,
    },
    Stdout {
        rights_base: u64,
        rights_inheriting: u64,
        fd_flags: FdFlags,
    },
    Stderr {
        rights_base: u64,
        rights_inheriting: u64,
        fd_flags: FdFlags,
    },
    Preopen {
        mount_idx: usize,
        rights_base: u64,
        rights_inheriting: u64,
        fd_flags: FdFlags,
        dir_handle: Option<FsHandle>,
        dir_stream: DirStreamState,
    },
    File {
        mount_idx: usize,
        handle: FsHandle,
        ino: u64,
        rel_path: String,
        is_dir: bool,
        removed: bool,
        dirty: bool,
        offset: u64,
        rights_base: u64,
        rights_inheriting: u64,
        fd_flags: FdFlags,
        dir_stream: DirStreamState,
    },
}

impl FdEntry {
    /// The flags and the two sets of rights, which every kind of descriptor has.
    pub(crate) fn status_mut(&mut self) -> (&mut FdFlags, &mut u64, &mut u64) {
        match self {
            Self::Stdin {
                fd_flags,
                rights_base,
                rights_inheriting,
            }
            | Self::Stdout {
                fd_flags,
                rights_base,
                rights_inheriting,
            }
            | Self::Stderr {
                fd_flags,
                rights_base,
                rights_inheriting,
            }
            | Self::Preopen {
                fd_flags,
                rights_base,
                rights_inheriting,
                ..
            }
            | Self::File {
                fd_flags,
                rights_base,
                rights_inheriting,
                ..
            } => (fd_flags, rights_base, rights_inheriting),
        }
    }
}

/// Complete WASI preview1 runtime state held inside a Wasmtime `Store`.
pub struct WasiState {
    args: Vec<String>,
    env: BTreeMap<String, String>,
    stdin_data: Vec<u8>,
    stdin_pos: usize,
    stdout: OutputBuffer,
    stderr: OutputBuffer,
    max_open_files: Option<usize>,
    max_file_calls: Option<u64>,
    file_calls_used: u64,
    /// The writes in a row that mounts the host serves answered with no byte taken.
    empty_writes: u32,
    staged_budget: StagedByteBudget,
    determinism: DeterminismState,
    file_record: FileRecord,
    pub(crate) mounts: Vec<MountEntry>,
    pub(crate) fds: BTreeMap<u32, FdEntry>,
    min_dynamic_fd: u32,
}

impl WasiState {
    /// Construct a validated WASI state from `config`, normalizing mount paths and assigning
    /// deterministic preopen descriptors starting at fd 3.
    pub fn new(config: WasiConfig) -> Result<Self, Errno> {
        let mut normalized: Vec<(String, bool, bool, MountBackend)> =
            Vec::with_capacity(config.mounts.len());
        let mut seen_paths: BTreeSet<String> = BTreeSet::new();
        let mut used_host_ids: BTreeSet<MountId> = BTreeSet::new();

        for spec in config.mounts {
            let guest_path = normalize_guest_mount_path(&spec.guest_path)?;
            if !seen_paths.insert(guest_path.clone()) {
                return Err(Errno::Exist);
            }
            if let MountBackend::Host { mount_id } = spec.backend {
                used_host_ids.insert(mount_id);
            }
            normalized.push((guest_path, spec.writable, spec.count_calls, spec.backend));
        }

        // Sort preopens deterministically by normalized guest path.
        normalized.sort_by(|a, b| a.0.cmp(&b.0));

        let all_paths: Vec<String> = normalized.iter().map(|(p, _, _, _)| p.clone()).collect();
        let mut mounts = Vec::with_capacity(normalized.len());
        let mut next_inline_id: MountId = 1;

        for (guest_path, writable, count_calls, backend) in normalized {
            let mount_id = match backend {
                MountBackend::Host { mount_id } => mount_id,
                MountBackend::Inline(_) => {
                    while used_host_ids.contains(&next_inline_id) {
                        next_inline_id = next_inline_id.wrapping_add(1);
                    }
                    let assigned = next_inline_id;
                    used_host_ids.insert(assigned);
                    next_inline_id = next_inline_id.wrapping_add(1);
                    assigned
                }
            };
            let nested_mounts = compute_nested_mounts(&guest_path, &all_paths);
            mounts.push(MountEntry {
                mount_id,
                guest_path,
                writable,
                count_calls,
                backend,
                nested_mounts,
            });
        }

        let stdio = |access| {
            access
                | rights::FD_FDSTAT_SET_FLAGS
                | rights::FD_FILESTAT_GET
                | rights::POLL_FD_READWRITE
        };
        let mut fds = BTreeMap::new();
        fds.insert(
            0,
            FdEntry::Stdin {
                rights_base: stdio(rights::FD_READ),
                rights_inheriting: 0,
                fd_flags: FdFlags::default(),
            },
        );
        fds.insert(
            1,
            FdEntry::Stdout {
                rights_base: stdio(rights::FD_WRITE),
                rights_inheriting: 0,
                fd_flags: FdFlags::default(),
            },
        );
        fds.insert(
            2,
            FdEntry::Stderr {
                rights_base: stdio(rights::FD_WRITE),
                rights_inheriting: 0,
                fd_flags: FdFlags::default(),
            },
        );

        let mut next_fd = 3u32;
        for (idx, mount) in mounts.iter().enumerate() {
            let (rights_base, rights_inheriting) = if mount.writable {
                (rights::DIR_RW, rights::ALL)
            } else {
                // Keep rights::ALL in rights_inheriting so libc openat() preserves FD_WRITE
                // when the guest requests O_WRONLY/O_RDWR/r+, allowing path_open to refuse
                // with EPERM instead of silently downgrading to a read-only open.
                (rights::DIR_RO, rights::ALL)
            };
            fds.insert(
                next_fd,
                FdEntry::Preopen {
                    mount_idx: idx,
                    rights_base,
                    rights_inheriting,
                    fd_flags: FdFlags::default(),
                    dir_handle: None,
                    dir_stream: DirStreamState::new(),
                },
            );
            next_fd += 1;
        }

        Ok(Self {
            args: config.args,
            env: config.env,
            stdin_data: config.stdin,
            stdin_pos: 0,
            stdout: OutputBuffer::new(
                config.stdout_limit,
                config.output_keep,
                config.stream_output,
            ),
            stderr: OutputBuffer::new(
                config.stderr_limit,
                config.output_keep,
                config.stream_output,
            ),
            max_open_files: config.max_open_files,
            max_file_calls: config.max_file_calls,
            file_calls_used: 0,
            empty_writes: 0,
            staged_budget: StagedByteBudget::new(config.max_staged_bytes),
            determinism: DeterminismState::new(config.determinism),
            file_record: FileRecord::default(),
            mounts,
            fds,
            min_dynamic_fd: next_fd,
        })
    }

    pub fn args(&self) -> &[String] {
        &self.args
    }

    pub fn env(&self) -> &BTreeMap<String, String> {
        &self.env
    }

    pub fn max_open_files(&self) -> Option<usize> {
        self.max_open_files
    }

    pub fn max_staged_bytes(&self) -> usize {
        self.staged_budget.limit()
    }

    pub fn staged_budget(&self) -> StagedByteBudget {
        self.staged_budget.clone()
    }

    pub fn determinism(&self) -> &DeterminismState {
        &self.determinism
    }

    pub fn determinism_mut(&mut self) -> &mut DeterminismState {
        &mut self.determinism
    }

    /// Number of currently open guest file/directory descriptors, excluding stdio and preopens.
    pub fn open_guest_fds(&self) -> usize {
        self.fds
            .values()
            .filter(|entry| matches!(entry, FdEntry::File { .. }))
            .count()
    }

    /// Whether one more filesystem backend call fits under `max_file_calls`.
    pub(crate) fn check_file_call_budget(&self) -> Result<(), WasiExit> {
        match self.max_file_calls {
            Some(limit) if self.file_calls_used >= limit => Err(WasiExit::OutOfFileCalls),
            _ => Ok(()),
        }
    }

    /// Charge one filesystem backend call against `max_file_calls` and record it in `FileRecord`.
    pub fn charge_file_call(&mut self, method: &str) -> Result<(), WasiExit> {
        self.check_file_call_budget()?;
        self.file_calls_used += 1;
        self.file_record.record_call(method);
        Ok(())
    }

    /// Charge one filesystem backend call against `max_file_calls`, returning `false` without
    /// trapping if the per-turn budget is already exhausted (used by ending write-back flushes).
    pub fn try_charge_file_call(&mut self, method: &str) -> bool {
        if let Some(limit) = self.max_file_calls
            && self.file_calls_used >= limit
        {
            return false;
        }
        self.file_calls_used += 1;
        self.file_record.record_call(method);
        true
    }

    /// The answer `count` to a write of `given` bytes, from a mount the host serves. A count past
    /// the bytes given is the mount's fault, since it would move the program past bytes it never
    /// sent. So is a count of 0 at the tenth in a row: a program that writes until all is taken
    /// would otherwise ask such a mount until a limit stopped it.
    pub(crate) fn checked_count(&mut self, count: u64, given: u64) -> Result<FsReply, FsError> {
        if count > given {
            return Err(FsError::fault(
                Errno::Io,
                format!(
                    "bad answer: a write's count is at most the {given} bytes given, not {count}"
                ),
            ));
        }
        if count > 0 {
            self.empty_writes = 0;
        } else if given > 0 {
            self.empty_writes = self.empty_writes.saturating_add(1);
            if self.empty_writes >= MAX_EMPTY_WRITES {
                return Err(FsError::fault(
                    Errno::Io,
                    format!(
                        "bad answer: {MAX_EMPTY_WRITES} writes in a row took none of their bytes"
                    ),
                ));
            }
        }
        Ok(FsReply::Written(count))
    }

    /// The path in the sandbox of `path`, a place in mount `mount_idx` named whole or relative
    /// to the mount, so the record names every place as the program does.
    pub(crate) fn sandbox_path(&self, mount_idx: usize, path: &str) -> String {
        if path.starts_with('/') {
            return path.to_string();
        }
        let mount = self.mounts[mount_idx].guest_path.trim_end_matches('/');
        if path.is_empty() {
            if mount.is_empty() {
                "/".to_string()
            } else {
                mount.to_string()
            }
        } else {
            format!("{mount}/{path}")
        }
    }

    /// Record what a failed call says: a fault when the folder's code failed, and a refused write
    /// when the call was to keep the program's writes. At the program's own call (`at` is
    /// `"call"`) a write counts as refused only when the folder said no, or had no room, or the
    /// caller's code failed, since an answer such as "exists" is the program's to handle. When a
    /// handle's writes are handed over, at a close, a sync, or the end, any failure loses them.
    pub(crate) fn record_failure(
        &mut self,
        mount_idx: usize,
        method: &str,
        paths: &[String],
        err: &FsError,
        write_at: Option<RefusedAt>,
    ) {
        let paths: Vec<String> = paths
            .iter()
            .map(|p| self.sandbox_path(mount_idx, p))
            .collect();
        if err.is_fault {
            let first = paths.first().cloned().unwrap_or_default();
            self.file_record
                .record_fault(method, &first, err.message.clone());
        }
        let Some(at) = write_at else { return };
        let cause = if err.is_fault {
            RefusedCause::Fault
        } else {
            match err.errno {
                Errno::Fbig => RefusedCause::Limit,
                Errno::Perm | Errno::Acces | Errno::Rofs | Errno::NoSpc | Errno::Dquot => {
                    RefusedCause::Denied
                }
                _ if at != RefusedAt::Call => RefusedCause::Denied,
                _ => return,
            }
        };
        let mount = self.mounts[mount_idx].guest_path.clone();
        self.file_record
            .record_refused(&mount, method, paths, err.errno, at, cause);
    }

    /// Record that the file-call limit kept a turn's end from handing descriptor `fd`'s writes
    /// over; they stay with the descriptor for a later turn.
    pub fn record_turn_end_limit(&mut self, fd: u32) {
        self.record_dropped_writes(fd, "sync", Errno::Io, RefusedCause::Limit);
    }

    /// Record the writes descriptor `fd` held as refused at the end, when no call was made that
    /// could have answered why.
    fn record_dropped_writes(&mut self, fd: u32, method: &str, errno: Errno, cause: RefusedCause) {
        if let Some((mount_idx, path)) = self.holds_writes(fd) {
            let mount = self.mounts[mount_idx].guest_path.clone();
            let path = self.sandbox_path(mount_idx, &path);
            self.file_record.record_refused(
                &mount,
                method,
                vec![path],
                errno,
                RefusedAt::End,
                cause,
            );
        }
    }

    /// Whether descriptor `fd` is a file open to write that its folder still holds, so a close
    /// keeps or drops what the program wrote to it.
    pub fn is_open_to_write(&self, fd: u32) -> bool {
        let removed = matches!(self.fds.get(&fd), Some(FdEntry::File { removed: true, .. }));
        !removed && self.holds_writes(fd).is_some()
    }

    /// The mount and path of descriptor `fd` when it is a file open to write, whose writes a
    /// close or a sync hands over.
    fn holds_writes(&self, fd: u32) -> Option<(usize, String)> {
        match self.fds.get(&fd) {
            Some(FdEntry::File {
                mount_idx,
                rel_path,
                is_dir: false,
                rights_base,
                ..
            }) if rights_base & rights::FD_WRITE != 0 => Some((*mount_idx, rel_path.clone())),
            _ => None,
        }
    }

    /// Record the failure of `method`, which was to hand over the writes descriptor `fd` held at
    /// the end. The writes are refused there, unless `named_later` says another entry will name
    /// them.
    fn record_lost_writes(&mut self, fd: u32, method: &str, err: &FsError, named_later: bool) {
        if let Some((mount_idx, path)) = self.holds_writes(fd) {
            let at = (!named_later).then_some(RefusedAt::End);
            self.record_failure(mount_idx, method, &[path], err, at);
        }
    }

    /// Record the writes descriptor `fd` held that a stop threw away. A mount served by the
    /// caller keeps a file's writes until its close, and the close a stop sends keeps none. A
    /// folder of the engine's own has written each write already, so it loses nothing.
    pub fn record_stopped_writes(&mut self, fd: u32) {
        let Some(FdEntry::File {
            mount_idx,
            removed: false,
            dirty: true,
            ..
        }) = self.fds.get(&fd)
        else {
            return;
        };
        if self.mounts[*mount_idx].is_inline() {
            return;
        }
        self.record_dropped_writes(fd, "close", Errno::Canceled, RefusedCause::Stopped);
    }

    /// Record the failure of a close the run's end sent for `fd`, before the descriptor leaves
    /// the table: the writes it held were not kept.
    pub fn record_exit_close(&mut self, fd: u32, err: &FsError) {
        self.record_lost_writes(fd, "close", err, false);
    }

    /// Record the failure of the sync a turn's end sent for `fd`: the writes stay with the
    /// descriptor for a later turn. With `stopped`, a stop came meanwhile, and the close it
    /// sends next names the writes.
    pub fn record_turn_end_sync(&mut self, fd: u32, err: &FsError, stopped: bool) {
        self.record_lost_writes(fd, "sync", err, stopped);
    }

    /// Reset per-turn stdin, stdout, stderr, file record, and per-turn file call counter for a session.
    pub fn reset_turn_io(
        &mut self,
        stdin: Vec<u8>,
        stdout_limit: Option<usize>,
        stderr_limit: Option<usize>,
        keep: OutputKeep,
        stream_output: bool,
    ) {
        self.stdin_data = stdin;
        self.stdin_pos = 0;
        self.file_calls_used = 0;
        self.file_record = FileRecord::default();
        self.stdout = OutputBuffer::new(stdout_limit, keep, stream_output);
        self.stderr = OutputBuffer::new(stderr_limit, keep, stream_output);
    }

    pub fn stdout_bytes(&self) -> Vec<u8> {
        self.stdout.captured()
    }

    pub fn stderr_bytes(&self) -> Vec<u8> {
        self.stderr.captured()
    }

    pub fn stdout_truncated(&self) -> bool {
        self.stdout.truncated()
    }

    pub fn stderr_truncated(&self) -> bool {
        self.stderr.truncated()
    }

    pub fn stdout_total_bytes(&self) -> u64 {
        self.stdout.total_bytes()
    }

    pub fn stderr_total_bytes(&self) -> u64 {
        self.stderr.total_bytes()
    }

    pub fn stdout_dropped_bytes(&self) -> u64 {
        self.stdout.dropped_bytes()
    }

    pub fn stderr_dropped_bytes(&self) -> u64 {
        self.stderr.dropped_bytes()
    }

    pub fn file_record(&self) -> &FileRecord {
        &self.file_record
    }

    pub fn take_file_record(&mut self) -> FileRecord {
        std::mem::take(&mut self.file_record)
    }

    /// Return all open non-preopen, non-stdio handles sorted ascending by guest descriptor number.
    pub fn open_handles_in_fd_order(&self) -> Vec<OpenHandleInfo> {
        let mut out = Vec::new();
        for (&fd, entry) in &self.fds {
            if let FdEntry::File {
                mount_idx, handle, ..
            } = entry
                && let Some(mount) = self.mounts.get(*mount_idx)
            {
                out.push(OpenHandleInfo {
                    fd,
                    mount_id: mount.mount_id,
                    handle: *handle,
                    is_inline: mount.is_inline(),
                });
            }
        }
        out
    }

    /// Return dirty, non-removed open writable host-mount file handles in ascending FD order:
    /// `(fd, mount_id, handle, mount_guest_path, rel_path)`.
    pub fn dirty_host_handles(&self) -> Vec<(u32, MountId, FsHandle, String, String)> {
        let mut out = Vec::new();
        for (&fd, entry) in &self.fds {
            if let FdEntry::File {
                mount_idx,
                handle,
                rel_path,
                is_dir: false,
                removed: false,
                dirty: true,
                ..
            } = entry
                && let Some(mount) = self.mounts.get(*mount_idx)
                && mount.writable
                && !mount.is_inline()
            {
                let norm_rel = if rel_path.is_empty() {
                    "/".to_string()
                } else {
                    format!("/{rel_path}")
                };
                out.push((
                    fd,
                    mount.mount_id,
                    *handle,
                    mount.guest_path.clone(),
                    norm_rel,
                ));
            }
        }
        out
    }

    /// Clear the dirty flag on `fd` after a successful host write-back flush.
    pub fn mark_fd_clean(&mut self, fd: u32) {
        if let Some(FdEntry::File { dirty, .. }) = self.fds.get_mut(&fd) {
            *dirty = false;
        }
    }

    /// Close a single inline file descriptor and remove it from the descriptor table.
    pub fn close_inline_fd(&mut self, fd: u32, commit: bool) -> Result<(), FsError> {
        let is_inline_file = matches!(
            self.fds.get(&fd),
            Some(FdEntry::File { mount_idx, .. })
                if self.mounts.get(*mount_idx).is_some_and(MountEntry::is_inline)
        );
        if !is_inline_file {
            return Err(FsError::errno(Errno::Badf));
        }
        let Some(FdEntry::File {
            mount_idx, handle, ..
        }) = self.fds.remove(&fd)
        else {
            return Err(FsError::errno(Errno::Badf));
        };
        if let MountBackend::Inline(ref fs) = self.mounts[mount_idx].backend {
            fs.close(handle, commit)?;
        }
        Ok(())
    }

    /// Close an inline descriptor at the run's end, and record the writes it held as refused
    /// when a close that keeps them fails.
    pub fn close_inline_fd_at_exit(&mut self, fd: u32, commit: bool) {
        let held = if commit { self.holds_writes(fd) } else { None };
        if let Err(err) = self.close_inline_fd(fd, commit)
            && let Some((mount_idx, path)) = held
        {
            self.record_failure(mount_idx, "close", &[path], &err, Some(RefusedAt::End));
        }
    }

    /// Remove a descriptor from the table after the host driver has closed its handle.
    pub fn remove_fd_after_host_close(&mut self, fd: u32) {
        self.fds.remove(&fd);
    }

    /// Take the folder handle of each preopen on a mount the host serves, in ascending
    /// descriptor order, so the run's end closes each once. A preopen opens one only when the
    /// program reads the preopen's own folder. One on an inline mount is closed when the state
    /// drops.
    pub fn take_host_preopen_dir_handles(&mut self) -> Vec<(MountId, FsHandle)> {
        let mut out = Vec::new();
        for entry in self.fds.values_mut() {
            if let FdEntry::Preopen {
                mount_idx,
                dir_handle,
                ..
            } = entry
                && let Some(mount) = self.mounts.get(*mount_idx)
                && !mount.is_inline()
                && let Some(handle) = dir_handle.take()
            {
                out.push((mount.mount_id, handle));
            }
        }
        out
    }

    /// Close all open inline descriptors and any lazily opened inline preopen directory handles.
    pub fn close_all_inline_handles(&mut self, commit: bool) {
        let file_fds: Vec<u32> = self
            .fds
            .iter()
            .filter_map(|(&fd, entry)| match entry {
                FdEntry::File { mount_idx, .. }
                    if self
                        .mounts
                        .get(*mount_idx)
                        .is_some_and(MountEntry::is_inline) =>
                {
                    Some(fd)
                }
                _ => None,
            })
            .collect();
        for fd in file_fds {
            let _ = self.close_inline_fd(fd, commit);
        }

        for entry in self.fds.values_mut() {
            if let FdEntry::Preopen {
                mount_idx,
                dir_handle,
                ..
            } = entry
                && let Some(h) = dir_handle.take()
                && let Some(MountEntry {
                    backend: MountBackend::Inline(fs),
                    ..
                }) = self.mounts.get(*mount_idx)
            {
                let _ = fs.close(h, commit);
            }
        }
    }

    pub(crate) fn file_record_mut(&mut self) -> &mut FileRecord {
        &mut self.file_record
    }

    /// Mark open descriptors pointing at `rel` (or beneath it) inside `mount_idx` as removed.
    pub(crate) fn mark_fds_removed(&mut self, mount_idx: usize, rel: &str) {
        let prefix = format!("{rel}/");
        for entry in self.fds.values_mut() {
            if let FdEntry::File {
                mount_idx: fd_mount,
                rel_path,
                removed,
                dirty,
                ..
            } = entry
                && *fd_mount == mount_idx
                && (rel_path == rel || rel_path.starts_with(&prefix))
            {
                *removed = true;
                *dirty = false;
            }
        }
    }

    /// Update cached mount-relative paths on open descriptors inside `mount_idx` after a rename.
    pub(crate) fn update_fds_after_rename(
        &mut self,
        mount_idx: usize,
        old_rel: &str,
        new_rel: &str,
    ) {
        if old_rel != new_rel {
            self.mark_fds_removed(mount_idx, new_rel);
        }
        let prefix = format!("{old_rel}/");
        for entry in self.fds.values_mut() {
            if let FdEntry::File {
                mount_idx: fd_mount,
                rel_path,
                removed,
                ..
            } = entry
                && *fd_mount == mount_idx
                && !*removed
            {
                if rel_path == old_rel {
                    *rel_path = new_rel.to_string();
                } else if let Some(rest) = rel_path.strip_prefix(&prefix) {
                    *rel_path = format!("{new_rel}/{rest}");
                }
            }
        }
    }

    pub(crate) fn alloc_fd(&self) -> Result<u32, Errno> {
        let mut candidate = self.min_dynamic_fd;
        while self.fds.contains_key(&candidate) {
            candidate = candidate.checked_add(1).ok_or(Errno::Mfile)?;
        }
        Ok(candidate)
    }

    pub(crate) fn stdin_remaining(&self) -> usize {
        self.stdin_data.len().saturating_sub(self.stdin_pos)
    }

    pub(crate) fn read_stdin(&mut self, max_bytes: usize) -> &[u8] {
        let start = self.stdin_pos.min(self.stdin_data.len());
        let end = start.saturating_add(max_bytes).min(self.stdin_data.len());
        self.stdin_pos = end;
        &self.stdin_data[start..end]
    }

    pub(crate) fn push_stdout(&mut self, bytes: &[u8]) -> bool {
        self.stdout.push(bytes);
        self.stdout.should_stream()
    }

    pub(crate) fn push_stderr(&mut self, bytes: &[u8]) -> bool {
        self.stderr.push(bytes);
        self.stderr.should_stream()
    }
}

impl Drop for WasiState {
    fn drop(&mut self) {
        self.close_all_inline_handles(false);
    }
}
