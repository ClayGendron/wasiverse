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
    if let Err(e) = write_guest_bytes(caller, mem, buf_ptr, &out) {
        return Ok(e.as_i32());
    }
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
    if let Err(e) = write_guest_bytes(caller, mem, path_ptr, &name) {
        return Ok(e.as_i32());
    }
    Ok(Errno::Success.as_i32())
}

fn handle_fd_fdstat_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    stat_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let info = match caller.data().wasi().fds.get(&fd) {
        Some(
            FdEntry::Stdin {
                rights_base,
                rights_inheriting,
                fd_flags,
            }
            | FdEntry::Stdout {
                rights_base,
                rights_inheriting,
                fd_flags,
            }
            | FdEntry::Stderr {
                rights_base,
                rights_inheriting,
                fd_flags,
            },
        ) => (
            // Captured memory/pipe stdio streams are non-TTY pipes (matching wasmtime-wasi).
            FileType::Unknown,
            *fd_flags,
            *rights_base,
            *rights_inheriting,
        ),
        Some(FdEntry::Preopen {
            rights_base,
            rights_inheriting,
            fd_flags,
            ..
        }) => (
            FileType::Directory,
            *fd_flags,
            *rights_base,
            *rights_inheriting,
        ),
        Some(FdEntry::File {
            is_dir,
            rights_base,
            rights_inheriting,
            fd_flags,
            ..
        }) => (
            if *is_dir {
                FileType::Directory
            } else {
                FileType::RegularFile
            },
            *fd_flags,
            *rights_base,
            *rights_inheriting,
        ),
        None => return Ok(Errno::Badf.as_i32()),
    };
    if let Err(e) = write_fdstat(caller, mem, stat_ptr, info.0, info.1, info.2, info.3)? {
        return Ok(e.as_i32());
    }
    Ok(Errno::Success.as_i32())
}

async fn handle_fd_fdstat_set_flags<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    flags: u16,
) -> WasmtimeResult<i32> {
    let parsed = match fd_flags_from_bits(flags) {
        Ok(f) => f,
        Err(e) => return Ok(e.as_i32()),
    };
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
        if let Err(e) = dispatch_fs(caller, mount_idx, req, vec![], false).await? {
            return Ok(e.as_i32());
        }
    }
    if let Some(entry) = caller.data_mut().wasi_mut().fds.get_mut(&fd) {
        match entry {
            FdEntry::Stdin { fd_flags, .. }
            | FdEntry::Stdout { fd_flags, .. }
            | FdEntry::Stderr { fd_flags, .. }
            | FdEntry::Preopen { fd_flags, .. }
            | FdEntry::File { fd_flags, .. } => *fd_flags = parsed,
        }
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
    let (base, inh) = match entry {
        FdEntry::Stdin {
            rights_base,
            rights_inheriting,
            ..
        }
        | FdEntry::Stdout {
            rights_base,
            rights_inheriting,
            ..
        }
        | FdEntry::Stderr {
            rights_base,
            rights_inheriting,
            ..
        }
        | FdEntry::Preopen {
            rights_base,
            rights_inheriting,
            ..
        }
        | FdEntry::File {
            rights_base,
            rights_inheriting,
            ..
        } => (rights_base, rights_inheriting),
    };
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
    let stat = match fetch_fd_stat(caller, fd).await? {
        Ok(st) => st,
        Err(e) => return Ok(e.as_i32()),
    };
    let determinism = caller.data().wasi().determinism();
    let final_stat = if determinism.normalize_filestat() {
        stat.normalized(determinism.normalized_file_time_ns())
    } else {
        stat
    };
    if let Err(e) = write_filestat(caller, mem, buf_ptr, &final_stat)? {
        return Ok(e.as_i32());
    }
    Ok(Errno::Success.as_i32())
}

enum StatTarget {
    Stdio,
    Preopen {
        mount_idx: usize,
        mount_id: u32,
    },
    File {
        mount_idx: usize,
        mount_id: u32,
        handle: FsHandle,
        rel_path: String,
    },
}

async fn fetch_fd_stat<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
) -> WasmtimeResult<Result<FileStat, Errno>> {
    let target = match caller.data().wasi().fds.get(&fd) {
        None => return Ok(Err(Errno::Badf)),
        Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
            StatTarget::Stdio
        }
        Some(FdEntry::Preopen { mount_idx, .. }) => StatTarget::Preopen {
            mount_idx: *mount_idx,
            mount_id: caller.data().wasi().mounts[*mount_idx].mount_id,
        },
        Some(FdEntry::File {
            mount_idx,
            handle,
            rel_path,
            ..
        }) => StatTarget::File {
            mount_idx: *mount_idx,
            mount_id: caller.data().wasi().mounts[*mount_idx].mount_id,
            handle: *handle,
            rel_path: rel_path.clone(),
        },
    };
    match target {
        StatTarget::Stdio => Ok(Ok(FileStat {
            dev: 0,
            ino: 0,
            file_type: FileType::Unknown,
            nlink: 1,
            size: 0,
            atim_ns: 0,
            mtim_ns: 0,
            ctim_ns: 0,
        })),
        StatTarget::Preopen {
            mount_idx,
            mount_id,
        } => {
            let req = FsRequest::StatPath {
                mount_id,
                path: String::new(),
                follow_symlinks: true,
            };
            match dispatch_fs(caller, mount_idx, req, vec![String::new()], false).await? {
                Ok(FsReply::Stat(st)) => Ok(Ok(st)),
                Ok(_) => Ok(Err(Errno::Io)),
                Err(e) => Ok(Err(e)),
            }
        }
        StatTarget::File {
            mount_idx,
            mount_id,
            handle,
            rel_path,
        } => {
            let req = FsRequest::StatHandle { mount_id, handle };
            match dispatch_fs(caller, mount_idx, req, vec![rel_path], false).await? {
                Ok(FsReply::Stat(st)) => Ok(Ok(st)),
                Ok(_) => Ok(Err(Errno::Io)),
                Err(e) => Ok(Err(e)),
            }
        }
    }
}

async fn handle_fd_filestat_set_size<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    size: u64,
) -> WasmtimeResult<i32> {
    let (mount_idx, mount_id, handle, rel_path, writable, has_right) = {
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
                    (*rights_base & rights::FD_FILESTAT_SET_SIZE) != 0,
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
    if !has_right {
        return Ok(Errno::Badf.as_i32());
    }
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
    let (a_spec, m_spec) = match parse_time_specs(atim, mtim, fst_flags) {
        Ok(specs) => specs,
        Err(e) => return Ok(e.as_i32()),
    };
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
