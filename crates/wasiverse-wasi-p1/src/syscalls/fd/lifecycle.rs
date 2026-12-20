#![forbid(unsafe_code)]
//! Descriptor lifecycle syscalls (`fd_advise`, `fd_allocate`, `fd_close`, `fd_renumber`, `fd_sync`, `fd_datasync`).

use super::super::{
    WASI_MODULE, check_interrupted_before_host, close_removed_handle, dispatch_fs, dispatch_fs_at,
    record_mount_rofs,
};
use crate::fs::{FsReply, FsRequest, WasiHostAccess};
use crate::state::{FdEntry, WasiState};
use crate::types::{Errno, rights};
use wasmtime::{Caller, Linker, Result as WasmtimeResult};

pub(super) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap(
        WASI_MODULE,
        "fd_advise",
        |caller: Caller<'_, T>, fd: i32, _offset: i64, _len: i64, advice: i32| -> i32 {
            handle_fd_advise(caller.data().wasi(), fd as u32, advice as u32)
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_allocate",
        |mut caller: Caller<'_, T>, (fd, offset, len): (i32, i64, i64)| {
            Box::new(async move {
                handle_fd_allocate(&mut caller, fd as u32, offset as u64, len as u64).await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_close",
        |mut caller: Caller<'_, T>, (fd,): (i32,)| {
            Box::new(async move { handle_fd_close(&mut caller, fd as u32).await })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_renumber",
        |mut caller: Caller<'_, T>, (from, to): (i32, i32)| {
            Box::new(async move { handle_fd_renumber(&mut caller, from as u32, to as u32).await })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_sync",
        |mut caller: Caller<'_, T>, (fd,): (i32,)| {
            Box::new(async move { handle_sync(&mut caller, fd as u32, false).await })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_datasync",
        |mut caller: Caller<'_, T>, (fd,): (i32,)| {
            Box::new(async move { handle_sync(&mut caller, fd as u32, true).await })
        },
    )?;
    Ok(())
}

fn handle_fd_advise(state: &WasiState, fd: u32, advice: u32) -> i32 {
    if advice > 5 {
        return Errno::Inval.as_i32();
    }
    match state.fds.get(&fd) {
        Some(FdEntry::File { is_dir: false, .. }) => Errno::Success.as_i32(),
        Some(FdEntry::File { is_dir: true, .. } | FdEntry::Preopen { .. }) => Errno::Badf.as_i32(),
        Some(_) => Errno::SPipe.as_i32(),
        None => Errno::Badf.as_i32(),
    }
}

async fn handle_fd_allocate<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    offset: u64,
    len: u64,
) -> WasmtimeResult<i32> {
    let Some(end) = offset.checked_add(len) else {
        return Ok(Errno::Fbig.as_i32());
    };
    let (mount_idx, mount_id, handle, rel_path, writable, has_write) = {
        let state = caller.data().wasi();
        match state.fds.get(&fd) {
            Some(FdEntry::File {
                mount_idx,
                handle,
                rel_path,
                is_dir,
                rights_base,
                ..
            }) => {
                if *is_dir {
                    return Ok(Errno::IsDir.as_i32());
                }
                let m = &state.mounts[*mount_idx];
                (
                    *mount_idx,
                    m.mount_id,
                    *handle,
                    rel_path.clone(),
                    m.writable,
                    (*rights_base & rights::FD_ALLOCATE) != 0,
                )
            }
            Some(FdEntry::Preopen { .. }) => return Ok(Errno::IsDir.as_i32()),
            Some(_) | None => return Ok(Errno::Badf.as_i32()),
        }
    };
    if !writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            mount_idx,
            "set_size",
            vec![rel_path],
        );
        return Ok(e.as_i32());
    }
    if !has_write {
        return Ok(Errno::Badf.as_i32());
    }
    let stat_req = FsRequest::StatHandle { mount_id, handle };
    let stat = match dispatch_fs(caller, mount_idx, stat_req, vec![rel_path.clone()], false).await?
    {
        Ok(FsReply::Stat(st)) => st,
        Ok(_) => return Ok(Errno::Io.as_i32()),
        Err(e) => return Ok(e.as_i32()),
    };
    if end > stat.size {
        let req = FsRequest::SetSize {
            mount_id,
            handle,
            size: end,
        };
        if let Err(e) = dispatch_fs(caller, mount_idx, req, vec![rel_path], true).await? {
            return Ok(e.as_i32());
        }
        if let Some(FdEntry::File { dirty, .. }) = caller.data_mut().wasi_mut().fds.get_mut(&fd) {
            *dirty = true;
        }
    }
    Ok(Errno::Success.as_i32())
}

/// Look for a stop before a file leaves the table to be closed: the interrupt, on a mount the
/// caller serves, and the file-call limit, on a mount that counts calls. A stopped run keeps
/// the file, and its ending closes it uncommitted with the run's other open files. Once a file
/// has left the table its close is always sent, so it is closed once on every path.
fn check_stop_before_closing<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    fd: u32,
) -> WasmtimeResult<()> {
    let mount_idx = match caller.data().wasi().fds.get(&fd) {
        Some(FdEntry::File { mount_idx, .. }) => *mount_idx,
        _ => return Ok(()),
    };
    check_interrupted_before_host(caller, mount_idx)?;
    let state = caller.data().wasi();
    if state.mounts[mount_idx].count_calls {
        state
            .check_file_call_budget()
            .map_err(wasmtime::Error::new)?;
    }
    Ok(())
}

async fn handle_fd_close<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
) -> WasmtimeResult<i32> {
    check_stop_before_closing(caller, fd)?;
    let removed = caller.data_mut().wasi_mut().fds.remove(&fd);
    match removed {
        None => Ok(Errno::Badf.as_i32()),
        Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
            Ok(Errno::Success.as_i32())
        }
        Some(FdEntry::Preopen {
            mount_idx,
            dir_handle,
            ..
        }) => {
            if let Some(handle) = dir_handle {
                let mount_id = caller.data().wasi().mounts[mount_idx].mount_id;
                let req = FsRequest::Close {
                    mount_id,
                    handle,
                    commit: false,
                    at_exit: false,
                };
                let _ = close_removed_handle(caller, mount_idx, req, vec![], false).await?;
            }
            Ok(Errno::Success.as_i32())
        }
        Some(FdEntry::File {
            mount_idx,
            handle,
            rel_path,
            is_dir,
            rights_base,
            ..
        }) => {
            let mount_id = caller.data().wasi().mounts[mount_idx].mount_id;
            let req = FsRequest::Close {
                mount_id,
                handle,
                commit: true,
                at_exit: false,
            };
            let held_writes = !is_dir && rights_base & rights::FD_WRITE != 0;
            match close_removed_handle(caller, mount_idx, req, vec![rel_path], held_writes).await? {
                Ok(_) => Ok(Errno::Success.as_i32()),
                Err(e) => Ok(e.as_i32()),
            }
        }
    }
}

async fn handle_fd_renumber<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    from_fd: u32,
    to_fd: u32,
) -> WasmtimeResult<i32> {
    if !caller.data().wasi().fds.contains_key(&from_fd) {
        return Ok(Errno::Badf.as_i32());
    }
    if from_fd == to_fd {
        return Ok(Errno::Success.as_i32());
    }
    check_stop_before_closing(caller, to_fd)?;
    if let Some(existing_to) = caller.data_mut().wasi_mut().fds.remove(&to_fd) {
        close_displaced_entry(caller, existing_to).await?;
    }
    if let Some(entry) = caller.data_mut().wasi_mut().fds.remove(&from_fd) {
        caller.data_mut().wasi_mut().fds.insert(to_fd, entry);
    }
    Ok(Errno::Success.as_i32())
}

async fn close_displaced_entry<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    entry: FdEntry,
) -> WasmtimeResult<()> {
    match entry {
        FdEntry::File {
            mount_idx,
            handle,
            rel_path,
            is_dir,
            rights_base,
            ..
        } => {
            let mount_id = caller.data().wasi().mounts[mount_idx].mount_id;
            let req = FsRequest::Close {
                mount_id,
                handle,
                commit: true,
                at_exit: false,
            };
            let held_writes = !is_dir && rights_base & rights::FD_WRITE != 0;
            let _ =
                close_removed_handle(caller, mount_idx, req, vec![rel_path], held_writes).await?;
        }
        FdEntry::Preopen {
            mount_idx,
            dir_handle: Some(handle),
            ..
        } => {
            let mount_id = caller.data().wasi().mounts[mount_idx].mount_id;
            let req = FsRequest::Close {
                mount_id,
                handle,
                commit: false,
                at_exit: false,
            };
            let _ = close_removed_handle(caller, mount_idx, req, vec![], false).await?;
        }
        _ => {}
    }
    Ok(())
}

async fn handle_sync<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    data_only: bool,
) -> WasmtimeResult<i32> {
    let (mount_idx, mount_id, handle, rel_path, writable, held_writes) = {
        let state = caller.data().wasi();
        match state.fds.get(&fd) {
            None => return Ok(Errno::Badf.as_i32()),
            Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
                return Ok(Errno::Inval.as_i32());
            }
            Some(FdEntry::Preopen { .. }) => return Ok(Errno::Success.as_i32()),
            Some(FdEntry::File {
                mount_idx,
                handle,
                rel_path,
                is_dir,
                rights_base,
                ..
            }) => {
                let m = &state.mounts[*mount_idx];
                (
                    *mount_idx,
                    m.mount_id,
                    *handle,
                    rel_path.clone(),
                    m.writable,
                    !is_dir && rights_base & rights::FD_WRITE != 0,
                )
            }
        }
    };
    if !writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            mount_idx,
            "sync",
            vec![rel_path],
        );
        return Ok(e.as_i32());
    }
    let req = FsRequest::Sync {
        mount_id,
        handle,
        data_only,
    };
    let write_at = held_writes.then_some("sync");
    match dispatch_fs_at(caller, mount_idx, req, vec![rel_path], write_at).await? {
        Ok(_) => {
            if let Some(FdEntry::File { dirty, .. }) = caller.data_mut().wasi_mut().fds.get_mut(&fd)
            {
                *dirty = false;
            }
            Ok(Errno::Success.as_i32())
        }
        Err(e) => Ok(e.as_i32()),
    }
}
