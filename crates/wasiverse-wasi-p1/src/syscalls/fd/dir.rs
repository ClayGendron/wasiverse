#![forbid(unsafe_code)]
//! Directory streaming syscall (`fd_readdir`).

use super::super::mem::{check_align, check_bounds, encode_dirent, get_memory, write_u32};
use super::super::{READDIR_PAGE_SIZE, WASI_MODULE, dispatch_fs};
use crate::fs::{AccessMode, FdFlags, FsHandle, FsReply, FsRequest, OpenFlags, WasiHostAccess};
use crate::state::{DirStreamState, FdEntry, WasiState};
use crate::types::{DirEntry, Errno, FileType, rights};
use wasmtime::{Caller, Linker, Result as WasmtimeResult};

pub(super) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "fd_readdir",
        |mut caller: Caller<'_, T>,
         (fd, buf_ptr, buf_len, cookie, bufused_ptr): (i32, i32, i32, i64, i32)| {
            Box::new(async move {
                handle_readdir(
                    &mut caller,
                    fd as u32,
                    buf_ptr as u32,
                    buf_len as u32 as usize,
                    cookie as u64,
                    bufused_ptr as u32,
                )
                .await
            })
        },
    )?;
    Ok(())
}

struct ReaddirHandle {
    mount_idx: usize,
    mount_id: u32,
    handle: FsHandle,
    dir_ino: u64,
    rel_path: String,
}

async fn ensure_readdir_handle<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
) -> WasmtimeResult<Result<ReaddirHandle, Errno>> {
    let preopen_open = {
        let state = caller.data().wasi();
        match state.fds.get(&fd) {
            None => return Ok(Err(Errno::Badf)),
            Some(FdEntry::Stdin { .. } | FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => {
                return Ok(Err(Errno::NotDir));
            }
            Some(FdEntry::File {
                mount_idx,
                handle,
                ino,
                rel_path,
                is_dir,
                rights_base,
                ..
            }) => {
                if !*is_dir {
                    return Ok(Err(Errno::NotDir));
                }
                if (*rights_base & rights::FD_READDIR) == 0 {
                    return Ok(Err(Errno::NotCapable));
                }
                return Ok(Ok(ReaddirHandle {
                    mount_idx: *mount_idx,
                    mount_id: state.mounts[*mount_idx].mount_id,
                    handle: *handle,
                    dir_ino: *ino,
                    rel_path: rel_path.clone(),
                }));
            }
            Some(FdEntry::Preopen {
                mount_idx,
                rights_base,
                dir_handle,
                ..
            }) => {
                if (*rights_base & rights::FD_READDIR) == 0 {
                    return Ok(Err(Errno::NotCapable));
                }
                let mount_id = state.mounts[*mount_idx].mount_id;
                if let Some(h) = *dir_handle {
                    return Ok(Ok(ReaddirHandle {
                        mount_idx: *mount_idx,
                        mount_id,
                        handle: h,
                        dir_ino: 1,
                        rel_path: String::new(),
                    }));
                }
                (*mount_idx, mount_id)
            }
        }
    };
    open_preopen_dir_handle(caller, fd, preopen_open.0, preopen_open.1).await
}

async fn open_preopen_dir_handle<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    mount_idx: usize,
    mount_id: u32,
) -> WasmtimeResult<Result<ReaddirHandle, Errno>> {
    let req = FsRequest::Open {
        mount_id,
        path: String::new(),
        folder_only: true,
        follow_symlinks: true,
        open_flags: OpenFlags::default(),
        access: AccessMode::ReadOnly,
        fd_flags: FdFlags::default(),
    };
    let opened = match dispatch_fs(caller, mount_idx, req, vec![String::new()], false).await? {
        Ok(FsReply::Opened(o)) => o,
        Ok(_) => return Ok(Err(Errno::Io)),
        Err(e) => return Ok(Err(e)),
    };
    if let Some(FdEntry::Preopen { dir_handle, .. }) = caller.data_mut().wasi_mut().fds.get_mut(&fd)
    {
        *dir_handle = Some(opened.handle);
    }
    Ok(Ok(ReaddirHandle {
        mount_idx,
        mount_id,
        handle: opened.handle,
        dir_ino: opened.stat.ino,
        rel_path: String::new(),
    }))
}

async fn next_readdir_entry<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    dir: &ReaddirHandle,
    cookie: u64,
    sort_readdir: bool,
) -> WasmtimeResult<Result<Option<DirEntry>, Errno>> {
    let cached = dir_stream_ref(caller.data().wasi(), fd).and_then(|s| {
        if s.is_eof(cookie) {
            Some(None)
        } else {
            s.cached_entry(cookie).cloned().map(Some)
        }
    });
    if let Some(entry_opt) = cached {
        return Ok(Ok(entry_opt));
    }
    if sort_readdir {
        let mut all_entries: Vec<DirEntry> = Vec::new();
        let mut cursor: Option<String> = None;
        loop {
            let req = FsRequest::ReaddirPage {
                mount_id: dir.mount_id,
                handle: dir.handle,
                cursor: cursor.clone(),
                max_entries: READDIR_PAGE_SIZE,
            };
            let page = match dispatch_fs(
                caller,
                dir.mount_idx,
                req,
                vec![dir.rel_path.clone()],
                false,
            )
            .await?
            {
                Ok(FsReply::DirPage(p)) => p,
                Ok(_) => return Ok(Err(Errno::Io)),
                Err(e) => return Ok(Err(e)),
            };
            let page_empty = page.entries.is_empty();
            all_entries.extend(page.entries);
            match page.next_cursor {
                Some(next) if !page_empty => cursor = Some(next),
                _ => break,
            }
        }
        all_entries.sort_by(|a, b| a.name.cmp(&b.name));
        if let Some(stream) = dir_stream_mut(caller.data_mut().wasi_mut(), fd) {
            stream.store_complete_listing(all_entries);
        }
        return Ok(Ok(
            dir_stream_ref(caller.data().wasi(), fd).and_then(|s| s.cached_entry(cookie).cloned())
        ));
    }
    let fetch_plan =
        dir_stream_ref(caller.data().wasi(), fd).and_then(|s| s.cursor_for_fetch(cookie));
    let Some((start_cookie, cursor)) = fetch_plan else {
        return Ok(Ok(None));
    };
    let req = FsRequest::ReaddirPage {
        mount_id: dir.mount_id,
        handle: dir.handle,
        cursor,
        max_entries: READDIR_PAGE_SIZE,
    };
    let page = match dispatch_fs(
        caller,
        dir.mount_idx,
        req,
        vec![dir.rel_path.clone()],
        false,
    )
    .await?
    {
        Ok(FsReply::DirPage(p)) => p,
        Ok(_) => return Ok(Err(Errno::Io)),
        Err(e) => return Ok(Err(e)),
    };
    if let Some(stream) = dir_stream_mut(caller.data_mut().wasi_mut(), fd) {
        stream.store_page(start_cookie, page.entries, page.next_cursor);
    }
    Ok(Ok(
        dir_stream_ref(caller.data().wasi(), fd).and_then(|s| s.cached_entry(cookie).cloned())
    ))
}

async fn handle_readdir<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    buf_ptr: u32,
    buf_len: usize,
    cookie: u64,
    bufused_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(bufused_ptr, 4, "bufused")?;
    let buf_range = match check_bounds(mem.data(&*caller).len(), buf_ptr, buf_len) {
        Ok(r) => r,
        Err(e) => return Ok(e.as_i32()),
    };
    let dir = match ensure_readdir_handle(caller, fd).await? {
        Ok(h) => h,
        Err(e) => return Ok(e.as_i32()),
    };
    if cookie == 0
        && let Some(stream) = dir_stream_mut(caller.data_mut().wasi_mut(), fd)
    {
        stream.reset();
    }

    let sort_readdir = caller.data().wasi().determinism().sort_readdir();
    let mut out = Vec::with_capacity(buf_len.min(4096));
    let mut cur_cookie = cookie;

    while out.len() < buf_len {
        let encoded = if cur_cookie == 0 {
            encode_dirent(1, dir.dir_ino, FileType::Directory, ".")
        } else if cur_cookie == 1 {
            encode_dirent(2, dir.dir_ino, FileType::Directory, "..")
        } else {
            let entry = match next_readdir_entry(caller, fd, &dir, cur_cookie, sort_readdir).await?
            {
                Ok(Some(e)) => e,
                Ok(None) => break,
                Err(e) => return Ok(e.as_i32()),
            };
            encode_dirent(cur_cookie + 1, entry.ino, entry.file_type, &entry.name)
        };
        let room = buf_len - out.len();
        if encoded.len() <= room {
            out.extend_from_slice(&encoded);
            cur_cookie += 1;
        } else {
            // Write partial trailing entry up to `buf_len` so `bufused == buf_len` signals
            // more directory entries to libc callers.
            out.extend_from_slice(&encoded[..room]);
            break;
        }
    }

    let used = out.len();
    mem.data_mut(&mut *caller)[buf_range.start..buf_range.start + used].copy_from_slice(&out);
    if let Err(e) = write_u32(caller, mem, bufused_ptr, used as u32, "bufused")? {
        return Ok(e.as_i32());
    }
    Ok(Errno::Success.as_i32())
}

fn dir_stream_ref(state: &WasiState, fd: u32) -> Option<&DirStreamState> {
    match state.fds.get(&fd) {
        Some(FdEntry::File { dir_stream, .. }) | Some(FdEntry::Preopen { dir_stream, .. }) => {
            Some(dir_stream)
        }
        _ => None,
    }
}

fn dir_stream_mut(state: &mut WasiState, fd: u32) -> Option<&mut DirStreamState> {
    match state.fds.get_mut(&fd) {
        Some(FdEntry::File { dir_stream, .. }) | Some(FdEntry::Preopen { dir_stream, .. }) => {
            Some(dir_stream)
        }
        _ => None,
    }
}
