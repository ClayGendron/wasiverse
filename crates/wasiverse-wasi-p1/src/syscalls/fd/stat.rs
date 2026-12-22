#![forbid(unsafe_code)]
//! Preopen, descriptor status (`fd_fdstat_*`), and file metadata (`fd_filestat_*`) syscalls.

use super::super::mem::{
    check_align, fd_flags_from_bits, get_memory, parse_time_specs, write_fdstat, write_filestat,
    write_guest_bytes,
};
use super::super::{WASI_MODULE, dispatch_fs, record_mount_rofs};
use crate::fs::{FsHandle, FsReply, FsRequest, WasiHostAccess};
use crate::state::FdEntry;
use crate::types::{Errno, FileStat, FileType, rights};
use wasmtime::{Caller, Linker, Result as WasmtimeResult};

pub(super) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap(
        WASI_MODULE,
        "fd_prestat_get",
        |mut caller: Caller<'_, T>, fd: i32, buf_ptr: i32| {
            handle_fd_prestat_get(&mut caller, fd as u32, buf_ptr as u32)
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "fd_prestat_dir_name",
        |mut caller: Caller<'_, T>, fd: i32, path_ptr: i32, path_len: i32| {
            handle_fd_prestat_dir_name(
                &mut caller,
                fd as u32,
                path_ptr as u32,
                path_len as u32 as usize,
            )
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "fd_fdstat_get",
        |mut caller: Caller<'_, T>, fd: i32, stat_ptr: i32| {
            handle_fd_fdstat_get(&mut caller, fd as u32, stat_ptr as u32)
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_fdstat_set_flags",
        |mut caller: Caller<'_, T>, (fd, flags): (i32, i32)| {
            Box::new(async move {
                handle_fd_fdstat_set_flags(&mut caller, fd as u32, flags as u16).await
            })
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "fd_fdstat_set_rights",
        |mut caller: Caller<'_, T>, fd: i32, base: i64, inh: i64| {
            handle_fd_fdstat_set_rights(&mut caller, fd as u32, base as u64, inh as u64)
        },
    )?;
    register_filestat_ops(linker)
}

fn register_filestat_ops<T: WasiHostAccess + 'static>(
    linker: &mut Linker<T>,
) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_filestat_get",
        |mut caller: Caller<'_, T>, (fd, buf_ptr): (i32, i32)| {
            Box::new(
                async move { handle_fd_filestat_get(&mut caller, fd as u32, buf_ptr as u32).await },
            )
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_filestat_set_size",
        |mut caller: Caller<'_, T>, (fd, size): (i32, i64)| {
            Box::new(async move {
                handle_fd_filestat_set_size(&mut caller, fd as u32, size as u64).await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_filestat_set_times",
        |mut caller: Caller<'_, T>, (fd, atim, mtim, fst_flags): (i32, i64, i64, i32)| {
            Box::new(async move {
                handle_fd_filestat_set_times(
                    &mut caller,
                    fd as u32,
                    atim as u64,
                    mtim as u64,
                    fst_flags as u16,
                )
                .await
            })
        },
    )?;
    Ok(())
}

fn handle_fd_prestat_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    buf_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(buf_ptr, 4, "prestat")?;
    let name_len = {
        let state = caller.data().wasi();
        match state.fds.get(&fd) {
            Some(FdEntry::Preopen { mount_idx, .. }) => {
                state.mounts[*mount_idx].guest_path.len() as u32
            }
            _ => return Ok(Errno::Badf.as_i32()),
        }
    };
    let mut out = [0u8; 8];
    out[0] = 0; // PREOPENTYPE_DIR
    out[4..8].copy_from_slice(&name_len.to_le_bytes());
    or_errno!(write_guest_bytes(caller, mem, buf_ptr, &out));
    Ok(Errno::Success.as_i32())
}

fn handle_fd_prestat_dir_name<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    path_ptr: u32,
    path_len: usize,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let name = {
        let state = caller.data().wasi();
        match state.fds.get(&fd) {
            Some(FdEntry::Preopen { mount_idx, .. }) => {
                state.mounts[*mount_idx].guest_path.as_bytes().to_vec()
            }
            _ => return Ok(Errno::Badf.as_i32()),
        }
    };
    if path_len < name.len() {
        return Ok(Errno::NameTooLong.as_i32());
    }
    or_errno!(write_guest_bytes(caller, mem, path_ptr, &name));
    Ok(Errno::Success.as_i32())
}

fn handle_fd_fdstat_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    stat_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let Some(entry) = caller.data_mut().wasi_mut().fds.get_mut(&fd) else {
        return Ok(Errno::Badf.as_i32());
    };
    let file_type = match entry {
        // Captured memory/pipe stdio streams are non-TTY pipes (matching wasmtime-wasi).
        FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. } => {
            FileType::Unknown
        }
        FdEntry::Preopen { .. } | FdEntry::File { is_dir: true, .. } => FileType::Directory,
        FdEntry::File { .. } => FileType::RegularFile,
    };
    let (fd_flags, rights_base, rights_inheriting) = entry.status_mut();
    let (fd_flags, base, inheriting) = (*fd_flags, *rights_base, *rights_inheriting);
    or_errno!(write_fdstat(
        caller, mem, stat_ptr, file_type, fd_flags, base, inheriting
    )?);
    Ok(Errno::Success.as_i32())
}

async fn handle_fd_fdstat_set_flags<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    flags: u16,
) -> WasmtimeResult<i32> {
    let parsed = or_errno!(fd_flags_from_bits(flags));
    let target = match caller.data().wasi().fds.get(&fd) {
        Some(FdEntry::File {
            mount_idx, handle, ..
        }) => {
            let mount_id = caller.data().wasi().mounts[*mount_idx].mount_id;
            Some((*mount_idx, mount_id, *handle))
        }
        Some(_) => None,
        None => return Ok(Errno::Badf.as_i32()),
    };
    if let Some((mount_idx, mount_id, handle)) = target {
        let req = FsRequest::SetFlags {
            mount_id,
            handle,
            fd_flags: parsed,
        };
        or_errno!(dispatch_fs(caller, mount_idx, req, vec![], false).await?);
    }
    if let Some(entry) = caller.data_mut().wasi_mut().fds.get_mut(&fd) {
        *entry.status_mut().0 = parsed;
    }
    Ok(Errno::Success.as_i32())
}

fn handle_fd_fdstat_set_rights<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    new_base: u64,
    new_inh: u64,
) -> WasmtimeResult<i32> {
    let Some(entry) = caller.data_mut().wasi_mut().fds.get_mut(&fd) else {
        return Ok(Errno::Badf.as_i32());
    };
    let (_, base, inh) = entry.status_mut();
    if (new_base & !*base) != 0 || (new_inh & !*inh) != 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    *base = new_base;
    *inh = new_inh;
    Ok(Errno::Success.as_i32())
}

async fn handle_fd_filestat_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    buf_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(buf_ptr, 8, "filestat")?;
    let stat = or_errno!(fetch_fd_stat(caller, fd).await?);
    let determinism = caller.data().wasi().determinism();
    let final_stat = if determinism.normalize_filestat() {
        stat.normalized(determinism.normalized_file_time_ns())
    } else {
        stat
    };
    or_errno!(write_filestat(caller, mem, buf_ptr, &final_stat)?);
    Ok(Errno::Success.as_i32())
}

async fn fetch_fd_stat<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
) -> WasmtimeResult<Result<FileStat, Errno>> {
    let state = caller.data().wasi();
    let (mount_idx, req, rel_path) = match state.fds.get(&fd) {
        None => return Ok(Err(Errno::Badf)),
        Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
            return Ok(Ok(FileStat {
                dev: 0,
                ino: 0,
                file_type: FileType::Unknown,
                nlink: 1,
                size: 0,
                atim_ns: 0,
                mtim_ns: 0,
                ctim_ns: 0,
            }));
        }
        Some(FdEntry::Preopen { mount_idx, .. }) => {
            let req = FsRequest::StatPath {
                mount_id: state.mounts[*mount_idx].mount_id,
                path: String::new(),
                follow_symlinks: true,
            };
            (*mount_idx, req, String::new())
        }
        Some(FdEntry::File {
            mount_idx,
            handle,
            rel_path,
            ..
        }) => {
            let req = FsRequest::StatHandle {
                mount_id: state.mounts[*mount_idx].mount_id,
                handle: *handle,
            };
            (*mount_idx, req, rel_path.clone())
        }
    };
    match dispatch_fs(caller, mount_idx, req, vec![rel_path], false).await? {
        Ok(FsReply::Stat(st)) => Ok(Ok(st)),
        Ok(_) => Ok(Err(Errno::Io)),
        Err(e) => Ok(Err(e)),
    }
}

/// The open file behind `fd` whose size a call may change under the right `right`: its mount,
/// its handle and its path. A read-only mount refuses before the right is looked at, and the
/// run's record names it.
pub(super) fn resizable_file<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    right: u64,
) -> Result<(usize, u32, FsHandle, String), Errno> {
    let state = caller.data().wasi();
    let (mount_idx, handle, rel_path, has_right) = match state.fds.get(&fd) {
        Some(FdEntry::File { is_dir: true, .. } | FdEntry::Preopen { .. }) => {
            return Err(Errno::IsDir);
        }
        Some(FdEntry::File {
            mount_idx,
            handle,
            rel_path,
            rights_base,
            ..
        }) => (
            *mount_idx,
            *handle,
            rel_path.clone(),
            (*rights_base & right) != 0,
        ),
        _ => return Err(Errno::Badf),
    };
    let mount = &state.mounts[mount_idx];
    let (mount_id, writable) = (mount.mount_id, mount.writable);
    if !writable {
        let state = caller.data_mut().wasi_mut();
        return Err(record_mount_rofs(
            state,
            mount_idx,
            "set_size",
            vec![rel_path],
        ));
    }
    if !has_right {
        return Err(Errno::Badf);
    }
    Ok((mount_idx, mount_id, handle, rel_path))
}

async fn handle_fd_filestat_set_size<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    size: u64,
) -> WasmtimeResult<i32> {
    let right = rights::FD_FILESTAT_SET_SIZE;
    let (mount_idx, mount_id, handle, rel_path) = or_errno!(resizable_file(caller, fd, right));
    let req = FsRequest::SetSize {
        mount_id,
        handle,
        size,
    };
    match dispatch_fs(caller, mount_idx, req, vec![rel_path], true).await? {
        Ok(_) => {
            if let Some(FdEntry::File { dirty, .. }) = caller.data_mut().wasi_mut().fds.get_mut(&fd)
            {
                *dirty = true;
            }
            Ok(Errno::Success.as_i32())
        }
        Err(e) => Ok(e.as_i32()),
    }
}

async fn handle_fd_filestat_set_times<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    atim: u64,
    mtim: u64,
    fst_flags: u16,
) -> WasmtimeResult<i32> {
    let (a_spec, m_spec) = or_errno!(parse_time_specs(atim, mtim, fst_flags));
    let (mount_idx, mount_id, handle, path_opt, rel_path, writable) = {
        let state = caller.data().wasi();
        match state.fds.get(&fd) {
            Some(FdEntry::File {
                mount_idx,
                handle,
                rel_path,
                ..
            }) => {
                let m = &state.mounts[*mount_idx];
                (
                    *mount_idx,
                    m.mount_id,
                    Some(*handle),
                    None,
                    rel_path.clone(),
                    m.writable,
                )
            }
            Some(FdEntry::Preopen { mount_idx, .. }) => {
                let m = &state.mounts[*mount_idx];
                (
                    *mount_idx,
                    m.mount_id,
                    None,
                    Some(String::new()),
                    String::new(),
                    m.writable,
                )
            }
            Some(_) | None => return Ok(Errno::Badf.as_i32()),
        }
    };
    if !writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            mount_idx,
            "set_times",
            vec![rel_path],
        );
        return Ok(e.as_i32());
    }
    let req = FsRequest::SetTimes {
        mount_id,
        path: path_opt,
        handle,
        follow_symlinks: true,
        atim: a_spec,
        mtim: m_spec,
    };
    match dispatch_fs(caller, mount_idx, req, vec![rel_path], true).await? {
        Ok(_) => Ok(Errno::Success.as_i32()),
        Err(e) => Ok(e.as_i32()),
    }
}
