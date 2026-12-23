#![forbid(unsafe_code)]
//! Descriptor I/O syscalls (`fd_read`, `fd_pread`, `fd_write`, `fd_pwrite`, `fd_seek`, `fd_tell`).

use super::super::mem::{
    check_align, gather_from_iovecs, get_memory, read_iovecs, scatter_to_iovecs, write_u32,
    write_u64,
};
use super::super::{WASI_MODULE, dispatch_fs, dispatch_raw, record_mount_rofs, yield_to_host};
use crate::fs::{
    FsHandle, FsReply, FsRequest, OutputStream, WasiHostAccess, WasiHostReply, WasiHostRequest,
    WriteTarget,
};
use crate::state::{FdEntry, MountBackend, WasiState};
use crate::types::{Errno, PREAD_CHUNK_BYTES, rights, whence};
use wasmtime::{Caller, Linker, Result as WasmtimeResult};

pub(super) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_read",
        |mut caller: Caller<'_, T>, (fd, iovs_ptr, iovs_len, nread_ptr): (i32, i32, i32, i32)| {
            Box::new(async move {
                handle_read(
                    &mut caller,
                    fd as u32,
                    iovs_ptr as u32,
                    iovs_len as u32,
                    None,
                    nread_ptr as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_pread",
        |mut caller: Caller<'_, T>,
         (fd, iovs_ptr, iovs_len, offset, nread_ptr): (i32, i32, i32, i64, i32)| {
            Box::new(async move {
                handle_read(
                    &mut caller,
                    fd as u32,
                    iovs_ptr as u32,
                    iovs_len as u32,
                    Some(offset as u64),
                    nread_ptr as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_write",
        |mut caller: Caller<'_, T>,
         (fd, iovs_ptr, iovs_len, nwritten_ptr): (i32, i32, i32, i32)| {
            Box::new(async move {
                handle_write(
                    &mut caller,
                    fd as u32,
                    iovs_ptr as u32,
                    iovs_len as u32,
                    None,
                    nwritten_ptr as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_pwrite",
        |mut caller: Caller<'_, T>,
         (fd, iovs_ptr, iovs_len, offset, nwritten_ptr): (i32, i32, i32, i64, i32)| {
            Box::new(async move {
                handle_write(
                    &mut caller,
                    fd as u32,
                    iovs_ptr as u32,
                    iovs_len as u32,
                    Some(offset as u64),
                    nwritten_ptr as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_seek",
        |mut caller: Caller<'_, T>,
         (fd, offset, whence_raw, newoffset_ptr): (i32, i64, i32, i32)| {
            Box::new(async move {
                handle_fd_seek(
                    &mut caller,
                    fd as u32,
                    offset,
                    whence_raw as u8,
                    newoffset_ptr as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "fd_tell",
        |mut caller: Caller<'_, T>, fd: i32, offset_ptr: i32| {
            handle_fd_tell(&mut caller, fd as u32, offset_ptr as u32)
        },
    )?;
    Ok(())
}

enum ReadSource {
    Stdin,
    File {
        mount_idx: usize,
        mount_id: u32,
        handle: FsHandle,
        read_off: u64,
        rel_path: String,
    },
}

fn resolve_read_source(
    state: &WasiState,
    fd: u32,
    explicit_offset: Option<u64>,
) -> Result<ReadSource, Errno> {
    match state.fds.get(&fd) {
        None => Err(Errno::Badf),
        Some(FdEntry::Stdin { rights_base, .. }) => {
            if explicit_offset.is_some() {
                return Err(Errno::SPipe);
            }
            if (*rights_base & rights::FD_READ) == 0 {
                return Err(Errno::Badf);
            }
            Ok(ReadSource::Stdin)
        }
        Some(FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => Err(Errno::Badf),
        Some(FdEntry::Preopen { .. }) => Err(Errno::IsDir),
        Some(FdEntry::File {
            mount_idx,
            handle,
            rel_path,
            is_dir,
            offset,
            rights_base,
            ..
        }) => {
            if *is_dir {
                return Err(Errno::IsDir);
            }
            if (*rights_base & rights::FD_READ) == 0 {
                return Err(Errno::Badf);
            }
            Ok(ReadSource::File {
                mount_idx: *mount_idx,
                mount_id: state.mounts[*mount_idx].mount_id,
                handle: *handle,
                read_off: explicit_offset.unwrap_or(*offset),
                rel_path: rel_path.clone(),
            })
        }
    }
}

async fn handle_read<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    iovs_ptr: u32,
    iovs_len: u32,
    explicit_offset: Option<u64>,
    nread_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(nread_ptr, 4, "nread")?;
    let iovecs = or_errno!(read_iovecs(caller, mem, iovs_ptr, iovs_len)?);
    let source = or_errno!(resolve_read_source(
        caller.data().wasi(),
        fd,
        explicit_offset
    ));
    match source {
        ReadSource::Stdin => {
            let capped = iovecs
                .iter()
                .fold(0usize, |acc, &(_, l)| acc.saturating_add(l))
                .min(PREAD_CHUNK_BYTES);
            let chunk = caller.data_mut().wasi_mut().read_stdin(capped).to_vec();
            let written = scatter_to_iovecs(caller, mem, &iovecs, 0, &chunk);
            or_errno!(write_u32(caller, mem, nread_ptr, written as u32, "nread")?);
            Ok(Errno::Success.as_i32())
        }
        ReadSource::File {
            mount_idx,
            mount_id,
            handle,
            read_off,
            rel_path,
        } => {
            let goal = call_goal(&iovecs);
            let mut done = 0usize;
            // The host reads one bounded piece at a time and hands it to the program before it
            // reads the next, so it never holds more than a piece. A piece that comes short is
            // the file's end, or all there is for now, and ends the call. The first piece's
            // refusal is the call's error, and a later one leaves the count of what was read,
            // as a short read does.
            while done < goal {
                if done > 0 {
                    caller.data().check_interrupted()?;
                }
                let asked = PREAD_CHUNK_BYTES.min(goal - done);
                let req = FsRequest::ReadAt {
                    mount_id,
                    handle,
                    offset: read_off.saturating_add(done as u64),
                    max_bytes: asked,
                };
                let bytes = match dispatch_fs(caller, mount_idx, req, vec![rel_path.clone()], false)
                    .await?
                {
                    Ok(FsReply::Bytes(b)) => b,
                    Ok(_) if done == 0 => return Ok(Errno::Io.as_i32()),
                    Err(e) if done == 0 => return Ok(e.as_i32()),
                    Ok(_) | Err(_) => break,
                };
                let piece = &bytes[..bytes.len().min(asked)];
                let placed = scatter_to_iovecs(caller, mem, &iovecs, done, piece);
                done = done.saturating_add(placed);
                if explicit_offset.is_none()
                    && let Some(FdEntry::File { offset, .. }) =
                        caller.data_mut().wasi_mut().fds.get_mut(&fd)
                {
                    *offset = offset.saturating_add(placed as u64);
                }
                if placed < asked {
                    break;
                }
            }
            or_errno!(write_u32(caller, mem, nread_ptr, done as u32, "nread")?);
            Ok(Errno::Success.as_i32())
        }
    }
}

struct FileWriteTarget {
    mount_idx: usize,
    mount_id: u32,
    handle: FsHandle,
    rel_path: String,
    target: WriteTarget,
}

enum WriteDest {
    Stdio(OutputStream),
    File(FileWriteTarget),
}

enum WriteLookup {
    Stdio(OutputStream),
    MountRofs(usize, String),
    File(FileWriteTarget),
}

fn resolve_write_dest(
    state: &mut WasiState,
    fd: u32,
    explicit_offset: Option<u64>,
) -> Result<WriteDest, Errno> {
    let lookup = match state.fds.get(&fd) {
        None => return Err(Errno::Badf),
        Some(FdEntry::Stdin { .. }) => {
            return Err(if explicit_offset.is_some() {
                Errno::SPipe
            } else {
                Errno::Badf
            });
        }
        Some(
            entry @ (FdEntry::Stdout { rights_base, .. } | FdEntry::Stderr { rights_base, .. }),
        ) => {
            if explicit_offset.is_some() {
                return Err(Errno::SPipe);
            }
            if (*rights_base & rights::FD_WRITE) == 0 {
                return Err(Errno::Badf);
            }
            let stream = match entry {
                FdEntry::Stdout { .. } => OutputStream::Stdout,
                _ => OutputStream::Stderr,
            };
            WriteLookup::Stdio(stream)
        }
        Some(FdEntry::Preopen { .. }) => return Err(Errno::IsDir),
        Some(FdEntry::File {
            mount_idx,
            handle,
            rel_path,
            is_dir,
            offset,
            rights_base,
            fd_flags,
            ..
        }) => {
            if *is_dir {
                return Err(Errno::IsDir);
            }
            let m = &state.mounts[*mount_idx];
            if (*rights_base & rights::FD_WRITE) == 0 {
                return Err(Errno::Badf);
            } else if !m.writable {
                WriteLookup::MountRofs(*mount_idx, rel_path.clone())
            } else {
                let target = match explicit_offset {
                    Some(off) => WriteTarget::At(off),
                    None if fd_flags.append => WriteTarget::Append,
                    None => WriteTarget::At(*offset),
                };
                WriteLookup::File(FileWriteTarget {
                    mount_idx: *mount_idx,
                    mount_id: m.mount_id,
                    handle: *handle,
                    rel_path: rel_path.clone(),
                    target,
                })
            }
        }
    };

    match lookup {
        WriteLookup::Stdio(s) => Ok(WriteDest::Stdio(s)),
        WriteLookup::MountRofs(idx, rel_path) => {
            Err(record_mount_rofs(state, idx, "write", vec![rel_path]))
        }
        WriteLookup::File(f) => Ok(WriteDest::File(f)),
    }
}

/// How many bytes one read or write call moves: the whole of its first buffer that holds any,
/// or its buffers together up to one piece where that is more. A program that hands one buffer
/// to a file finds all of it stored, or filled as far as the file goes, and one that names the
/// same bytes in many buffers gains nothing.
fn call_goal(iovecs: &[(u32, usize)]) -> usize {
    let total = iovecs
        .iter()
        .fold(0usize, |acc, &(_, len)| acc.saturating_add(len));
    let first = iovecs
        .iter()
        .map(|&(_, len)| len)
        .find(|&len| len > 0)
        .unwrap_or(0);
    total.min(first.max(PREAD_CHUNK_BYTES))
}

async fn handle_write<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    iovs_ptr: u32,
    iovs_len: u32,
    explicit_offset: Option<u64>,
    nwritten_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(nwritten_ptr, 4, "nwritten")?;
    let iovecs = or_errno!(read_iovecs(caller, mem, iovs_ptr, iovs_len)?);
    let goal = call_goal(&iovecs);
    let mut done = 0usize;
    // The host copies one bounded piece at a time and stores it before it copies the next, so
    // it never holds more than a piece. A piece the file system refuses or stores short ends
    // the call: the first piece's refusal is the call's error, and a later one leaves the count
    // of what was stored, as a short write does.
    loop {
        if done > 0 {
            caller.data().check_interrupted()?;
        }
        let at = explicit_offset.map(|off| off.saturating_add(done as u64));
        let dest = match resolve_write_dest(caller.data_mut().wasi_mut(), fd, at) {
            Ok(d) => d,
            Err(e) if done == 0 => return Ok(e.as_i32()),
            Err(_) => break,
        };
        // Copy only after validating descriptor and writability.
        let piece = PREAD_CHUNK_BYTES.min(goal - done);
        let payload = gather_from_iovecs(caller, mem, &iovecs, done, piece);
        let asked = payload.len();
        let stored = match dest {
            WriteDest::Stdio(stream) => write_stdio(caller, stream, payload).await?,
            WriteDest::File(file) => write_file(caller, fd, file, payload, at.is_some()).await?,
        };
        match stored {
            Ok(n) => {
                done = done.saturating_add(n);
                if n < asked || done >= goal {
                    break;
                }
            }
            Err(e) if done == 0 => return Ok(e.as_i32()),
            Err(_) => break,
        }
    }
    or_errno!(write_u32(
        caller,
        mem,
        nwritten_ptr,
        done as u32,
        "nwritten"
    )?);
    Ok(Errno::Success.as_i32())
}

/// Hand one piece to an output stream. The count is the piece's length: a stream at its limit
/// keeps what its limit allows and the program is told all of it went.
async fn write_stdio<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    stream: OutputStream,
    payload: Vec<u8>,
) -> WasmtimeResult<Result<usize, Errno>> {
    let total_len = payload.len();
    let should_stream = match stream {
        OutputStream::Stdout => caller.data_mut().wasi_mut().push_stdout(&payload),
        OutputStream::Stderr => caller.data_mut().wasi_mut().push_stderr(&payload),
    };
    if should_stream && !payload.is_empty() {
        let req = WasiHostRequest::OutputFlush {
            stream,
            bytes: payload,
        };
        let reply = yield_to_host(caller, req).await;
        caller.data().check_interrupted()?;
        if let WasiHostReply::OutputFlushed { broken_pipe: true } = reply {
            return Ok(Err(Errno::Pipe));
        }
    }
    Ok(Ok(total_len))
}

/// Store one piece in a file and move the descriptor's place past it, unless the call named
/// its own offset.
async fn write_file<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    file: FileWriteTarget,
    payload: Vec<u8>,
    positional: bool,
) -> WasmtimeResult<Result<usize, Errno>> {
    let req = FsRequest::Write {
        mount_id: file.mount_id,
        handle: file.handle,
        target: file.target,
        data: payload,
    };
    let written = match dispatch_fs(
        caller,
        file.mount_idx,
        req,
        vec![file.rel_path.clone()],
        true,
    )
    .await?
    {
        Ok(FsReply::Written(n)) => n,
        Ok(_) => return Ok(Err(Errno::Io)),
        Err(e) => return Ok(Err(e)),
    };
    if !positional {
        let append_end = match file.target {
            WriteTarget::Append => append_end(caller, &file).await,
            WriteTarget::At(_) => None,
        };
        if let Some(FdEntry::File { offset, dirty, .. }) =
            caller.data_mut().wasi_mut().fds.get_mut(&fd)
        {
            *offset = append_end.unwrap_or_else(|| offset.saturating_add(written));
            *dirty = true;
        }
    } else if let Some(FdEntry::File { dirty, .. }) = caller.data_mut().wasi_mut().fds.get_mut(&fd)
    {
        *dirty = true;
    }
    Ok(Ok(written as usize))
}

/// Where the append just made to `file` ended: as its mount says, and by the file's size on a
/// mount that cannot, one the caller serves among them.
async fn append_end<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    file: &FileWriteTarget,
) -> Option<u64> {
    if let MountBackend::Inline(fs) = &caller.data().wasi().mounts[file.mount_idx].backend
        && let Some(end) = fs.append_end(file.handle)
    {
        return Some(end);
    }
    let req = FsRequest::StatHandle {
        mount_id: file.mount_id,
        handle: file.handle,
    };
    match dispatch_raw(caller, file.mount_idx, req).await {
        Ok(FsReply::Stat(st)) => Some(st.size),
        _ => None,
    }
}

async fn handle_fd_seek<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    offset: i64,
    whence_raw: u8,
    newoffset_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(newoffset_ptr, 8, "newoffset")?;
    let (mount_idx, mount_id, handle, cur_off, rel_path) = {
        let state = caller.data().wasi();
        match state.fds.get(&fd) {
            None => return Ok(Errno::Badf.as_i32()),
            Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
                return Ok(Errno::SPipe.as_i32());
            }
            Some(FdEntry::Preopen { .. }) => return Ok(Errno::Badf.as_i32()),
            Some(FdEntry::File {
                mount_idx,
                handle,
                rel_path,
                is_dir,
                offset: off,
                rights_base,
                ..
            }) => {
                if *is_dir || (*rights_base & rights::FD_SEEK) == 0 {
                    return Ok(Errno::Badf.as_i32());
                }
                let mount_id = state.mounts[*mount_idx].mount_id;
                (*mount_idx, mount_id, *handle, *off, rel_path.clone())
            }
        }
    };
    let new_off = match whence_raw {
        whence::SET => match u64::try_from(offset) {
            Ok(v) => v,
            Err(_) => return Ok(Errno::Inval.as_i32()),
        },
        whence::CUR => match cur_off.checked_add_signed(offset) {
            Some(v) => v,
            None => return Ok(Errno::Inval.as_i32()),
        },
        whence::END => {
            let req = FsRequest::StatHandle { mount_id, handle };
            let stat = match dispatch_fs(caller, mount_idx, req, vec![rel_path], false).await? {
                Ok(FsReply::Stat(st)) => st,
                Ok(_) => return Ok(Errno::Io.as_i32()),
                Err(e) => return Ok(e.as_i32()),
            };
            match stat.size.checked_add_signed(offset) {
                Some(v) => v,
                None => return Ok(Errno::Inval.as_i32()),
            }
        }
        _ => return Ok(Errno::Inval.as_i32()),
    };
    if let Some(FdEntry::File { offset: off, .. }) = caller.data_mut().wasi_mut().fds.get_mut(&fd) {
        *off = new_off;
    }
    or_errno!(write_u64(caller, mem, newoffset_ptr, new_off, "newoffset")?);
    Ok(Errno::Success.as_i32())
}

fn handle_fd_tell<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    offset_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(offset_ptr, 8, "offset")?;
    let off = match caller.data().wasi().fds.get(&fd) {
        None => return Ok(Errno::Badf.as_i32()),
        Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
            return Ok(Errno::SPipe.as_i32());
        }
        Some(FdEntry::Preopen { .. }) => return Ok(Errno::Badf.as_i32()),
        Some(FdEntry::File {
            is_dir,
            offset,
            rights_base,
            ..
        }) => {
            if *is_dir || (*rights_base & rights::FD_TELL) == 0 {
                return Ok(Errno::Badf.as_i32());
            }
            *offset
        }
    };
    or_errno!(write_u64(caller, mem, offset_ptr, off, "offset")?);
    Ok(Errno::Success.as_i32())
}
