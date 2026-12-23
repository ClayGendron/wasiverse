#![forbid(unsafe_code)]
//! Registration and shared mount-dispatch helpers for all 46 WASI preview1 functions.

/// The value of an `Ok`, or the call returns the errno of its `Err`.
macro_rules! or_errno {
    ($result:expr) => {
        match $result {
            Ok(value) => value,
            Err(e) => return Ok(e.as_i32()),
        }
    };
}

mod args_env;
mod clock_rand;
mod fd;
mod mem;
mod path;
mod poll_sock;

pub use crate::fs::{WasiHostAccess, WasiHostReply, WasiHostRequest};

use crate::fs::{FsError, FsHandle, FsReply, FsRequest, HandleFs};
use crate::state::{FdEntry, MountBackend, WasiState};
use crate::types::Errno;
use crate::words::{RefusedAt, RefusedCause};
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use wasmtime::{Caller, Error as WasmtimeError, Linker, Result as WasmtimeResult};

pub(crate) const WASI_MODULE: &str = "wasi_snapshot_preview1";
pub(crate) const READDIR_PAGE_SIZE: usize = 256;

/// All 46 canonical WASI snapshot preview1 function names.
pub const ALL_WASI_P1_FUNCTIONS: [&str; 46] = [
    "args_get",
    "args_sizes_get",
    "clock_res_get",
    "clock_time_get",
    "environ_get",
    "environ_sizes_get",
    "fd_advise",
    "fd_allocate",
    "fd_close",
    "fd_datasync",
    "fd_fdstat_get",
    "fd_fdstat_set_flags",
    "fd_fdstat_set_rights",
    "fd_filestat_get",
    "fd_filestat_set_size",
    "fd_filestat_set_times",
    "fd_pread",
    "fd_prestat_dir_name",
    "fd_prestat_get",
    "fd_pwrite",
    "fd_read",
    "fd_readdir",
    "fd_renumber",
    "fd_seek",
    "fd_sync",
    "fd_tell",
    "fd_write",
    "path_create_directory",
    "path_filestat_get",
    "path_filestat_set_times",
    "path_link",
    "path_open",
    "path_readlink",
    "path_remove_directory",
    "path_rename",
    "path_symlink",
    "path_unlink_file",
    "poll_oneoff",
    "proc_exit",
    "proc_raise",
    "random_get",
    "sched_yield",
    "sock_accept",
    "sock_recv",
    "sock_send",
    "sock_shutdown",
];

/// Register all 46 `wasi_snapshot_preview1` functions on `linker`.
pub fn register_wasi_p1<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    args_env::register(linker)?;
    clock_rand::register(linker)?;
    fd::register(linker)?;
    path::register(linker)?;
    poll_sock::register(linker)?;
    Ok(())
}

/// Snapshot remaining fuel into the host store data and yield `req` to the outer step driver.
pub(crate) fn yield_to_host<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    req: WasiHostRequest,
) -> Pin<Box<dyn Future<Output = WasiHostReply> + Send>> {
    if let Ok(rem) = caller.get_fuel() {
        caller.data().record_fuel_remaining(rem);
    }
    caller.data().yield_host(req)
}

pub(crate) fn record_mount_rofs(
    state: &mut WasiState,
    mount_idx: usize,
    method: &str,
    paths: Vec<String>,
) -> Errno {
    let mount_path = state.mounts[mount_idx].guest_path.clone();
    let paths = paths
        .iter()
        .map(|p| state.sandbox_path(mount_idx, p))
        .collect();
    state.file_record_mut().record_refused(
        &mount_path,
        method,
        paths,
        Errno::Perm,
        RefusedAt::Call,
        RefusedCause::ReadOnly,
    );
    Errno::Perm
}

pub(crate) fn exec_inline(fs: &Arc<dyn HandleFs>, req: &FsRequest) -> Result<FsReply, FsError> {
    match req {
        FsRequest::Open {
            path,
            folder_only,
            follow_symlinks,
            open_flags,
            access,
            fd_flags,
            ..
        } => fs
            .open(
                path,
                *folder_only,
                *follow_symlinks,
                *open_flags,
                *access,
                *fd_flags,
            )
            .map(FsReply::Opened),
        FsRequest::ReadAt {
            handle,
            offset,
            max_bytes,
            ..
        } => fs.read_at(*handle, *offset, *max_bytes).map(FsReply::Bytes),
        FsRequest::Write {
            handle,
            target,
            data,
            ..
        } => fs.write(*handle, *target, data).map(FsReply::Written),
        FsRequest::SetSize { handle, size, .. } => {
            fs.set_size(*handle, *size).map(|()| FsReply::Unit)
        }
        FsRequest::SetFlags {
            handle, fd_flags, ..
        } => fs.set_flags(*handle, *fd_flags).map(|()| FsReply::Unit),
        FsRequest::StatHandle { handle, .. } => fs.stat_handle(*handle).map(FsReply::Stat),
        FsRequest::Sync {
            handle, data_only, ..
        } => fs.sync(*handle, *data_only).map(|()| FsReply::Unit),
        FsRequest::Close { handle, commit, .. } => {
            fs.close(*handle, *commit).map(|()| FsReply::Unit)
        }
        FsRequest::ReaddirPage {
            handle,
            cursor,
            max_entries,
            ..
        } => fs
            .readdir_page(*handle, cursor.as_deref(), *max_entries)
            .map(FsReply::DirPage),
        _ => exec_inline_path_ops(fs, req),
    }
}

fn exec_inline_path_ops(fs: &Arc<dyn HandleFs>, req: &FsRequest) -> Result<FsReply, FsError> {
    match req {
        FsRequest::StatPath {
            path,
            follow_symlinks,
            ..
        } => fs.stat_path(path, *follow_symlinks).map(FsReply::Stat),
        FsRequest::Mkdir { path, .. } => fs.mkdir(path).map(|()| FsReply::Unit),
        FsRequest::Remove { path, .. } => fs.unlink(path).map(|()| FsReply::Unit),
        FsRequest::Rmdir { path, .. } => fs.rmdir(path).map(|()| FsReply::Unit),
        FsRequest::Rename {
            old_path, new_path, ..
        } => fs.rename(old_path, new_path).map(|()| FsReply::Unit),
        FsRequest::SetTimes {
            path,
            handle,
            follow_symlinks,
            atim,
            mtim,
            ..
        } => fs
            .set_times(path.as_deref(), *handle, *follow_symlinks, *atim, *mtim)
            .map(|()| FsReply::Unit),
        FsRequest::Readlink { path, .. } => fs.readlink(path).map(FsReply::LinkTarget),
        FsRequest::Symlink {
            target, link_path, ..
        } => fs.symlink(target, link_path).map(|()| FsReply::Unit),
        FsRequest::Link {
            old_path,
            new_path,
            follow_symlinks,
            ..
        } => fs
            .link(old_path, new_path, *follow_symlinks)
            .map(|()| FsReply::Unit),
        _ => unreachable!("handle operations handled by exec_inline"),
    }
}

/// Read the interrupt before a call on a mount the caller serves, since that call runs the
/// caller's code, which a cancelled or timed-out run must not do. A mount served inline asks
/// no one, so it skips the reading.
pub(crate) fn check_interrupted_before_host<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    mount_idx: usize,
) -> WasmtimeResult<()> {
    if is_host_mount(caller, mount_idx) {
        caller.data().check_interrupted()?;
    }
    Ok(())
}

fn is_host_mount<T: WasiHostAccess>(caller: &Caller<'_, T>, mount_idx: usize) -> bool {
    matches!(
        caller.data().wasi().mounts[mount_idx].backend,
        MountBackend::Host { .. }
    )
}

pub(crate) async fn dispatch_fs<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    req: FsRequest,
    record_paths: Vec<String>,
    is_write: bool,
) -> WasmtimeResult<Result<FsReply, Errno>> {
    dispatch_fs_at(
        caller,
        mount_idx,
        req,
        record_paths,
        is_write.then_some(RefusedAt::Call),
    )
    .await
}

/// Charge and send a call, as `dispatch_fs` does, which keeps the program's writes at
/// `write_at` when it names a place: at the call, a close, or a sync.
pub(crate) async fn dispatch_fs_at<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    req: FsRequest,
    record_paths: Vec<String>,
    write_at: Option<RefusedAt>,
) -> WasmtimeResult<Result<FsReply, Errno>> {
    check_interrupted_before_host(caller, mount_idx)?;
    let count_calls = caller.data().wasi().mounts[mount_idx].count_calls;
    if count_calls
        && let Err(exit) = caller
            .data_mut()
            .wasi_mut()
            .charge_file_call(req.method_name())
    {
        return Err(WasmtimeError::new(exit));
    }
    send_fs(caller, mount_idx, req, record_paths, write_at).await
}

/// Close a handle whose descriptor has already left the table. Nothing else would close it,
/// so the close is sent whatever has stopped the run since: it is neither refused at the
/// file-call limit nor held back by the interrupt, which is read after it as after any call.
///
/// `held_writes` says the descriptor was a file open to write, so a close that commits hands
/// its writes over, and its failure records them as refused at the close.
pub(crate) async fn close_removed_handle<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    req: FsRequest,
    record_paths: Vec<String>,
    held_writes: bool,
) -> WasmtimeResult<Result<FsReply, Errno>> {
    if caller.data().wasi().mounts[mount_idx].count_calls {
        caller
            .data_mut()
            .wasi_mut()
            .try_charge_file_call(req.method_name());
    }
    let commits = matches!(req, FsRequest::Close { commit: true, .. });
    let write_at = (commits && held_writes).then_some(RefusedAt::Close);
    send_fs(caller, mount_idx, req, record_paths, write_at).await
}

/// Send a call that has been charged, read the interrupt after a call on a served mount, and
/// record what a failure says. `write_at` names where the call keeps the program's writes, at
/// the call, a close, or a sync, and is `None` for a call that keeps none.
async fn send_fs<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    req: FsRequest,
    record_paths: Vec<String>,
    write_at: Option<RefusedAt>,
) -> WasmtimeResult<Result<FsReply, Errno>> {
    let method = req.method_name();
    let mount_id = req.mount_id();
    let closes = match &req {
        FsRequest::Close { handle, .. } => Some(*handle),
        _ => None,
    };
    let given_up_before = caller.data().times_given_up();
    let raw = dispatch_raw(caller, mount_idx, req).await;
    if let Some(handle) = closes
        && was_given_up(caller, given_up_before, &raw)
    {
        discard_handle(caller, mount_idx, mount_id, handle).await;
    }
    if is_host_mount(caller, mount_idx)
        && let Err(stop) = caller.data().check_interrupted()
    {
        if let Ok(FsReply::Opened(opened)) = &raw {
            // The program never gets this file, so no ending of the run would close it.
            discard_handle(caller, mount_idx, mount_id, opened.handle).await;
        }
        return Err(stop);
    }
    match raw {
        Ok(reply) => Ok(Ok(reply)),
        Err(fs_err) => {
            caller.data_mut().wasi_mut().record_failure(
                mount_idx,
                method,
                &record_paths,
                &fs_err,
                write_at,
            );
            Ok(Err(fs_err.errno))
        }
    }
}

/// Whether the caller gave up the call that `reply` is for, having been given up on `before`
/// times when it was made. The call then never reached the mount.
fn was_given_up<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    before: u64,
    reply: &Result<FsReply, FsError>,
) -> bool {
    caller.data().times_given_up() != before
        && matches!(reply, Err(e) if !e.is_fault && e.errno == Errno::Canceled)
}

/// Close `handle` on its mount, keeping nothing. A close the caller gives up is made again, so
/// the mount can let go of the file.
pub(crate) async fn discard_handle<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    mount_id: u32,
    handle: FsHandle,
) {
    loop {
        let before = caller.data().times_given_up();
        let req = FsRequest::close(mount_id, handle, false);
        let reply = dispatch_raw(caller, mount_idx, req).await;
        if !was_given_up(caller, before, &reply) {
            return;
        }
    }
}

pub(crate) async fn dispatch_raw<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    req: FsRequest,
) -> Result<FsReply, FsError> {
    let inline = match &caller.data().wasi().mounts[mount_idx].backend {
        MountBackend::Inline(fs) => Some(Arc::clone(fs)),
        MountBackend::Host { .. } => None,
    };
    if let Some(fs) = inline {
        exec_inline(&fs, &req)
    } else {
        let given = match &req {
            FsRequest::Write { data, .. } => data.len() as u64,
            _ => 0,
        };
        match yield_to_host(caller, WasiHostRequest::Fs(req)).await {
            WasiHostReply::Fs(Ok(FsReply::Written(count))) => {
                caller.data_mut().wasi_mut().checked_count(count, given)
            }
            WasiHostReply::Fs(res) => sized(res),
            _ => Err(FsError::fault(
                Errno::Io,
                "host driver returned mismatched reply for filesystem request",
            )),
        }
    }
}

/// A host's reply, with a stat whose size is 2^63 or more made the mount's fault. A program
/// reads a size as a signed number, so such a size would reach it as a negative one. Every
/// mount a host serves answers through here, in each library and by path or by handle.
fn sized(res: Result<FsReply, FsError>) -> Result<FsReply, FsError> {
    let size = match &res {
        Ok(FsReply::Stat(st)) => st.size,
        Ok(FsReply::Opened(o)) => o.stat.size,
        _ => return res,
    };
    if size > i64::MAX as u64 {
        return Err(FsError::fault(
            Errno::Io,
            format!("bad answer: a stat's size is less than 2^63, not {size}"),
        ));
    }
    res
}

/// Directory descriptor metadata used by relative `path_*` syscalls.
pub(crate) struct DirContext {
    pub mount_idx: usize,
    pub mount_id: u32,
    pub mount_guest_path: String,
    pub dir_rel: String,
    pub nested_mounts: Vec<String>,
    pub rights_base: u64,
    pub rights_inheriting: u64,
    pub writable: bool,
}

pub(crate) fn dir_context(state: &WasiState, fd: u32) -> Result<DirContext, Errno> {
    match state.fds.get(&fd) {
        Some(FdEntry::Preopen {
            mount_idx,
            rights_base,
            rights_inheriting,
            ..
        }) => {
            let m = &state.mounts[*mount_idx];
            Ok(DirContext {
                mount_idx: *mount_idx,
                mount_id: m.mount_id,
                mount_guest_path: m.guest_path.clone(),
                dir_rel: String::new(),
                nested_mounts: m.nested_mounts.clone(),
                rights_base: *rights_base,
                rights_inheriting: *rights_inheriting,
                writable: m.writable,
            })
        }
        Some(FdEntry::File {
            mount_idx,
            rel_path,
            is_dir,
            removed,
            rights_base,
            rights_inheriting,
            ..
        }) => {
            if !*is_dir {
                return Err(Errno::NotDir);
            }
            if *removed {
                return Err(Errno::NoEnt);
            }
            let m = &state.mounts[*mount_idx];
            Ok(DirContext {
                mount_idx: *mount_idx,
                mount_id: m.mount_id,
                mount_guest_path: m.guest_path.clone(),
                dir_rel: rel_path.clone(),
                nested_mounts: m.nested_mounts.clone(),
                rights_base: *rights_base,
                rights_inheriting: *rights_inheriting,
                writable: m.writable,
            })
        }
        Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
            Err(Errno::NotDir)
        }
        None => Err(Errno::Badf),
    }
}
