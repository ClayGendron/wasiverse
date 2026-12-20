#![forbid(unsafe_code)]
//! WASI preview1 path (`path_*`) syscalls and subtree rename tracking.

use super::mem::{
    check_align, fd_flags_from_bits, get_memory, open_flags_from_bits, parse_time_specs,
    read_raw_path, write_filestat, write_guest_bytes, write_u32,
};
use super::{
    DirContext, READDIR_PAGE_SIZE, WASI_MODULE, dir_context, dispatch_fs, dispatch_raw,
    record_mount_rofs,
};
use crate::fs::{
    AccessMode, FdFlags, FsHandle, FsReply, FsRequest, OpenFlags, OpenedHandle, WasiHostAccess,
};
use crate::path::{
    ResolvedPath, check_rename_descendant_length, crosses_nested_mount, resolve_guest_path,
};
use crate::state::{DirStreamState, FdEntry, MountBackend};
use crate::types::{Errno, FileType, MAX_NAME_BYTES, MAX_PATH_BYTES, lookupflags, oflags, rights};
use std::collections::VecDeque;
use wasmtime::{Caller, Linker, Memory, Result as WasmtimeResult};

pub(crate) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    register_open_and_stat_ops(linker)?;
    register_times_and_readlink_ops(linker)?;
    register_dir_entry_ops(linker)?;
    register_rename_and_link_ops(linker)?;
    Ok(())
}

fn register_open_and_stat_ops<T: WasiHostAccess + 'static>(
    linker: &mut Linker<T>,
) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "path_open",
        |mut caller: Caller<'_, T>,
         (
            fd,
            dirflags,
            path_ptr,
            path_len,
            oflags_raw,
            fs_rights_base,
            fs_rights_inheriting,
            fdflags_raw,
            opened_fd_ptr,
        ): (i32, i32, i32, i32, i32, i64, i64, i32, i32)| {
            Box::new(async move {
                let args = PathOpenArgs {
                    fd: fd as u32,
                    dirflags: dirflags as u32,
                    path_ptr: path_ptr as u32,
                    path_len: path_len as u32,
                    oflags_raw: oflags_raw as u16,
                    req_base: fs_rights_base as u64,
                    req_inh: fs_rights_inheriting as u64,
                    fdflags_raw: fdflags_raw as u16,
                    opened_fd_ptr: opened_fd_ptr as u32,
                };
                handle_path_open(&mut caller, args).await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "path_filestat_get",
        |mut caller: Caller<'_, T>,
         (fd, flags, path_ptr, path_len, buf_ptr): (i32, i32, i32, i32, i32)| {
            Box::new(async move {
                handle_path_filestat_get(
                    &mut caller,
                    fd as u32,
                    flags as u32,
                    path_ptr as u32,
                    path_len as u32,
                    buf_ptr as u32,
                )
                .await
            })
        },
    )?;
    Ok(())
}

fn register_times_and_readlink_ops<T: WasiHostAccess + 'static>(
    linker: &mut Linker<T>,
) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "path_filestat_set_times",
        |mut caller: Caller<'_, T>,
         (fd, flags, path_ptr, path_len, atim, mtim, fst_flags): (
            i32,
            i32,
            i32,
            i32,
            i64,
            i64,
            i32,
        )| {
            Box::new(async move {
                handle_path_filestat_set_times(
                    &mut caller,
                    fd as u32,
                    flags as u32,
                    path_ptr as u32,
                    path_len as u32,
                    atim as u64,
                    mtim as u64,
                    fst_flags as u16,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "path_readlink",
        |mut caller: Caller<'_, T>,
         (fd, path_ptr, path_len, buf_ptr, buf_len, bufused_ptr): (
            i32,
            i32,
            i32,
            i32,
            i32,
            i32,
        )| {
            Box::new(async move {
                handle_path_readlink(
                    &mut caller,
                    fd as u32,
                    path_ptr as u32,
                    path_len as u32,
                    buf_ptr as u32,
                    buf_len as u32 as usize,
                    bufused_ptr as u32,
                )
                .await
            })
        },
    )?;
    Ok(())
}

fn register_dir_entry_ops<T: WasiHostAccess + 'static>(
    linker: &mut Linker<T>,
) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "path_create_directory",
        |mut caller: Caller<'_, T>, (fd, path_ptr, path_len): (i32, i32, i32)| {
            Box::new(async move {
                handle_path_create_directory(
                    &mut caller,
                    fd as u32,
                    path_ptr as u32,
                    path_len as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "path_unlink_file",
        |mut caller: Caller<'_, T>, (fd, path_ptr, path_len): (i32, i32, i32)| {
            Box::new(async move {
                handle_path_unlink_file(&mut caller, fd as u32, path_ptr as u32, path_len as u32)
                    .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "path_remove_directory",
        |mut caller: Caller<'_, T>, (fd, path_ptr, path_len): (i32, i32, i32)| {
            Box::new(async move {
                handle_path_remove_directory(
                    &mut caller,
                    fd as u32,
                    path_ptr as u32,
                    path_len as u32,
                )
                .await
            })
        },
    )?;
    Ok(())
}

fn register_rename_and_link_ops<T: WasiHostAccess + 'static>(
    linker: &mut Linker<T>,
) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "path_rename",
        |mut caller: Caller<'_, T>,
         (old_fd, old_ptr, old_len, new_fd, new_ptr, new_len): (
            i32,
            i32,
            i32,
            i32,
            i32,
            i32,
        )| {
            Box::new(async move {
                handle_path_rename(
                    &mut caller,
                    old_fd as u32,
                    old_ptr as u32,
                    old_len as u32,
                    new_fd as u32,
                    new_ptr as u32,
                    new_len as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "path_symlink",
        |mut caller: Caller<'_, T>,
         (old_ptr, old_len, fd, new_ptr, new_len): (i32, i32, i32, i32, i32)| {
            Box::new(async move {
                handle_path_symlink(
                    &mut caller,
                    old_ptr as u32,
                    old_len as u32,
                    fd as u32,
                    new_ptr as u32,
                    new_len as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "path_link",
        |mut caller: Caller<'_, T>,
         (old_fd, old_flags, old_ptr, old_len, new_fd, new_ptr, new_len): (
            i32,
            i32,
            i32,
            i32,
            i32,
            i32,
            i32,
        )| {
            Box::new(async move {
                handle_path_link(
                    &mut caller,
                    old_fd as u32,
                    old_flags as u32,
                    old_ptr as u32,
                    old_len as u32,
                    new_fd as u32,
                    new_ptr as u32,
                    new_len as u32,
                )
                .await
            })
        },
    )?;
    Ok(())
}

// ---------------------------------------------------------------------------
// Shared path helpers
// ---------------------------------------------------------------------------

fn resolve_dir_and_path<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    mem: Memory,
    fd: u32,
    path_ptr: u32,
    path_len: u32,
) -> Result<(DirContext, ResolvedPath), Errno> {
    let raw_path = read_raw_path(caller, mem, path_ptr, path_len)?;
    let ctx = dir_context(caller.data().wasi(), fd)?;
    let resolved = resolve_guest_path(
        &ctx.mount_guest_path,
        &ctx.dir_rel,
        &raw_path,
        &ctx.nested_mounts,
    )?;
    Ok((ctx, resolved))
}

/// Whether a path that names a folder, by a last `/` or `.`, names one: a folder is `Ok`,
/// anything else `ENOTDIR`, and a path that is not there gives its lookup's own error.
async fn named_folder<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    resolved: &ResolvedPath,
) -> WasmtimeResult<Result<(), Errno>> {
    is_folder(caller, ctx, resolved, true).await
}

/// Whether the path's last name is a folder, looked at through a last link when `follow` is
/// set: a folder is `Ok`, anything else `ENOTDIR`, and a name that is not there gives its
/// lookup's own error.
async fn is_folder<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    resolved: &ResolvedPath,
    follow: bool,
) -> WasmtimeResult<Result<(), Errno>> {
    // The descriptor's own folder is one, and costs the file system no call to say so.
    if resolved.rel == ctx.dir_rel {
        return Ok(Ok(()));
    }
    Ok(match stat_of(caller, ctx, resolved, follow).await? {
        Ok(FileType::Directory) => Ok(()),
        Ok(_) => Err(Errno::NotDir),
        Err(e) => Err(e),
    })
}

/// The type of the path's last name, looked at through a last link when `follow` is set, or
/// the lookup's own error.
async fn stat_of<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    resolved: &ResolvedPath,
    follow: bool,
) -> WasmtimeResult<Result<FileType, Errno>> {
    stat_type(caller, ctx, &resolved.rel, &resolved.guest_abs, follow).await
}

/// Most links a walk follows before it gives up, as many as a Linux host follows.
const MAX_LINKS_WALKED: usize = 40;

/// The path walked a part at a time, where a `..` climbs out of a name. A `..` names the parent
/// of a folder only, so after a file it is ENOTDIR and after a missing name ENOENT. It climbs
/// out of a link from where the link leads, as on a Linux host, so each name it climbs out of
/// is looked at without following it, and a link is read and walked in its place. A `..` of
/// the path's own never climbs above the descriptor's folder, and one in a link's target never
/// above the mount's root, so a link that leads out is refused. No name it passes through
/// crosses into a mount inside this one, and no path it passes through is longer than a path
/// may be. A path with no such climb is returned as it is.
async fn walk_climbs<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    mut resolved: ResolvedPath,
) -> WasmtimeResult<Result<ResolvedPath, Errno>> {
    if resolved.walk.is_empty() {
        return Ok(Ok(resolved));
    }
    let mut walked = Walked::new(&ctx.mount_guest_path);
    for part in ctx.dir_rel.split('/').filter(|s| !s.is_empty()) {
        if !walked.push(part) {
            return Ok(Err(Errno::NameTooLong));
        }
    }
    let floor = walked.depth();
    // Each part still to walk, and whether it comes from a link's target.
    let mut queue: VecDeque<(String, bool)> = std::mem::take(&mut resolved.walk)
        .into_iter()
        .map(|part| (part, false))
        .collect();
    let mut links = 0usize;
    while let Some((part, from_link)) = queue.pop_front() {
        if part != ".." {
            if !walked.push(&part) {
                return Ok(Err(Errno::NameTooLong));
            }
            if crosses_nested_mount(&walked.abs, &ctx.nested_mounts) {
                return Ok(Err(Errno::Perm));
            }
            continue;
        }
        if walked.depth() <= if from_link { 0 } else { floor } {
            return Ok(Err(Errno::Perm));
        }
        let rel = walked.rel().to_string();
        let guest_abs = walked.abs.clone();
        match stat_type(caller, ctx, &rel, &guest_abs, false).await? {
            Ok(FileType::Directory) => walked.pop(),
            Ok(FileType::SymbolicLink) => {
                links += 1;
                if links > MAX_LINKS_WALKED {
                    return Ok(Err(Errno::Loop));
                }
                let target = match link_target(caller, ctx, rel, guest_abs).await? {
                    Ok(target) => target,
                    Err(e) => return Ok(Err(e)),
                };
                walked.pop();
                queue.push_front((part, from_link));
                for seg in target.split('/').rev() {
                    if !seg.is_empty() && seg != "." {
                        queue.push_front((seg.to_string(), true));
                    }
                }
            }
            Ok(_) => return Ok(Err(Errno::NotDir)),
            Err(e) => return Ok(Err(e)),
        }
    }
    resolved.rel = walked.rel().to_string();
    resolved.guest_abs = walked.abs;
    Ok(Ok(resolved))
}

/// The guest path a walk has reached, kept whole so a step costs the length of one name and
/// never the length of the path.
struct Walked {
    abs: String,
    /// Where the mount's own guest path ends in `abs`.
    root: usize,
    /// The length of `abs` before each name pushed.
    marks: Vec<usize>,
}

impl Walked {
    fn new(mount_guest_path: &str) -> Self {
        Self {
            abs: mount_guest_path.to_string(),
            root: mount_guest_path.len(),
            marks: Vec::new(),
        }
    }

    /// Add `name`, or refuse it, with `false`, where the path would be longer than a path may
    /// be.
    fn push(&mut self, name: &str) -> bool {
        let slash = usize::from(!self.abs.ends_with('/'));
        if self.abs.len() + slash + name.len() > MAX_PATH_BYTES {
            return false;
        }
        self.marks.push(self.abs.len());
        if slash == 1 {
            self.abs.push('/');
        }
        self.abs.push_str(name);
        true
    }

    fn pop(&mut self) {
        if let Some(mark) = self.marks.pop() {
            self.abs.truncate(mark);
        }
    }

    fn depth(&self) -> usize {
        self.marks.len()
    }

    /// The path inside the mount, with no leading `/`.
    fn rel(&self) -> &str {
        self.abs[self.root..].trim_start_matches('/')
    }
}

/// Where the link at `rel` leads, as a path a walk can take inside the mount. A link to an
/// absolute path is never followed, and a target a guest path could not spell is refused.
async fn link_target<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    rel: String,
    guest_abs: String,
) -> WasmtimeResult<Result<String, Errno>> {
    let req = FsRequest::Readlink {
        mount_id: ctx.mount_id,
        path: rel,
    };
    let target = match dispatch_fs(caller, ctx.mount_idx, req, vec![guest_abs], false).await? {
        Ok(FsReply::LinkTarget(target)) => target,
        Ok(_) => return Ok(Err(Errno::Io)),
        Err(e) => return Ok(Err(e)),
    };
    Ok(if target.is_empty() {
        Err(Errno::NoEnt)
    } else if target.len() > MAX_PATH_BYTES {
        Err(Errno::NameTooLong)
    } else if target.starts_with('/') {
        Err(Errno::Perm)
    } else if target.contains('\0') || target.contains('\\') {
        Err(Errno::Inval)
    } else if target.split('/').any(|seg| seg.len() > MAX_NAME_BYTES) {
        Err(Errno::NameTooLong)
    } else {
        Ok(target)
    })
}

/// The type of the name at `rel`, looked at through a last link when `follow` is set, or the
/// lookup's own error.
async fn stat_type<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    rel: &str,
    guest_abs: &str,
    follow: bool,
) -> WasmtimeResult<Result<FileType, Errno>> {
    let req = FsRequest::StatPath {
        mount_id: ctx.mount_id,
        path: rel.to_string(),
        follow_symlinks: follow,
    };
    let paths = vec![guest_abs.to_string()];
    Ok(
        match dispatch_fs(caller, ctx.mount_idx, req, paths, false).await? {
            Ok(FsReply::Stat(st)) => Ok(st.file_type),
            Ok(_) => Err(Errno::Io),
            Err(e) => Err(e),
        },
    )
}

/// The errno for a new name whose path names a folder, by a last `/`, `.`, or `..`: a new name
/// is never made there. A name that is there is EEXIST. A last `.` or `..` looks through the
/// name to the folder it names, so a file there is ENOTDIR. A last `/` alone looks at the name
/// itself, so any name there, a link that points nowhere too, is EEXIST. A missing name is
/// ENOENT.
async fn new_name_naming_a_folder<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    resolved: &ResolvedPath,
) -> WasmtimeResult<Errno> {
    let found = if resolved.last_is_dots() {
        named_folder(caller, ctx, resolved).await?
    } else {
        stat_of(caller, ctx, resolved, false).await?.map(|_| ())
    };
    Ok(match found {
        Ok(()) => Errno::Exist,
        Err(e) => e,
    })
}

async fn close_abandoned_handle<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    mount_id: u32,
    handle: FsHandle,
) {
    let _ = dispatch_raw(
        caller,
        mount_idx,
        FsRequest::Close {
            mount_id,
            handle,
            commit: false,
        },
    )
    .await;
}

// ---------------------------------------------------------------------------
// path_open
// ---------------------------------------------------------------------------

struct PathOpenArgs {
    fd: u32,
    dirflags: u32,
    path_ptr: u32,
    path_len: u32,
    oflags_raw: u16,
    req_base: u64,
    req_inh: u64,
    fdflags_raw: u16,
    opened_fd_ptr: u32,
}

fn open_access_mode(req_base: u64, open_flags: OpenFlags, fd_flags: FdFlags) -> (bool, AccessMode) {
    let wants_write = (req_base & rights::FD_WRITE) != 0
        || open_flags.create
        || open_flags.truncate
        || fd_flags.append;
    let wants_read = (req_base & (rights::FD_READ | rights::FD_READDIR)) != 0;
    let access = match (wants_write, wants_read) {
        (true, true) => AccessMode::ReadWrite,
        (true, false) => AccessMode::WriteOnly,
        (false, _) => AccessMode::ReadOnly,
    };
    (wants_write, access)
}

async fn handle_path_open<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    args: PathOpenArgs,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(args.opened_fd_ptr, 4, "opened_fd")?;
    let open_flags = match open_flags_from_bits(args.oflags_raw) {
        Ok(f) => f,
        Err(e) => return Ok(e.as_i32()),
    };
    let fd_flags = match fd_flags_from_bits(args.fdflags_raw) {
        Ok(f) => f,
        Err(e) => return Ok(e.as_i32()),
    };
    let (ctx, resolved) =
        match resolve_dir_and_path(caller, mem, args.fd, args.path_ptr, args.path_len) {
            Ok(pair) => pair,
            Err(e) => return Ok(e.as_i32()),
        };

    // A create never makes a file where a last `/` asks for a folder. The name itself is never
    // looked up, so the answer is EISDIR whatever is there, on a read-only folder too, once the
    // folders before it are found. A last `.` or `..` names a folder that is there, and is left
    // to the open below.
    if open_flags.create && resolved.trailing_slash && !resolved.last_is_dots() {
        // A read-only folder's descriptor never holds the right to create, and a create there
        // that would make nothing is answered as on a writable one.
        let wanted = if ctx.writable {
            open_flags
        } else {
            OpenFlags {
                create: false,
                ..open_flags
            }
        };
        if let Err(e) = open_rights(&ctx, wanted) {
            return Ok(e.as_i32());
        }
        let resolved = match walk_climbs(caller, &ctx, resolved).await? {
            Ok(walked) => walked,
            Err(e) => return Ok(e.as_i32()),
        };
        if let Err(e) = parent_is_a_folder(caller, &ctx, &resolved).await? {
            return Ok(e.as_i32());
        }
        return Ok(Errno::IsDir.as_i32());
    }

    let (wants_write, access) = open_access_mode(args.req_base, open_flags, fd_flags);
    let wasi = caller.data_mut().wasi_mut();
    if let Err(e) = validate_open_access(wasi, &ctx, &resolved.guest_abs, open_flags, wants_write) {
        return Ok(e.as_i32());
    }
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };

    // `O_DIRECTORY` and a last `/` ask the same thing, so the request names it once.
    let folder_only = (args.oflags_raw & oflags::DIRECTORY) != 0 || resolved.trailing_slash;
    // A last `/` or `.` makes a link the path's folder rather than its last part, so the link
    // is followed even when the program asked for none, as stat does. The file system still
    // follows no link out of its mount or grant.
    let req = FsRequest::Open {
        mount_id: ctx.mount_id,
        path: resolved.rel.clone(),
        folder_only,
        follow_symlinks: (args.dirflags & lookupflags::SYMLINK_FOLLOW) != 0
            || resolved.trailing_slash,
        open_flags,
        access,
        fd_flags,
    };
    let paths = vec![resolved.guest_abs.clone()];
    let opened = match dispatch_fs(caller, ctx.mount_idx, req, paths, wants_write).await? {
        Ok(FsReply::Opened(o)) => o,
        Ok(_) => return Ok(Errno::Io.as_i32()),
        Err(e) => return Ok(e.as_i32()),
    };
    finalize_opened_fd(
        caller,
        mem,
        &ctx,
        resolved.rel,
        opened,
        folder_only,
        access,
        args.req_base,
        args.req_inh,
        fd_flags,
        args.opened_fd_ptr,
    )
    .await
}

fn open_rights(ctx: &DirContext, open_flags: OpenFlags) -> Result<(), Errno> {
    if (ctx.rights_base & rights::PATH_OPEN) == 0 {
        return Err(Errno::NotCapable);
    }
    if open_flags.create && (ctx.rights_base & rights::PATH_CREATE_FILE) == 0 {
        return Err(Errno::NotCapable);
    }
    Ok(())
}

/// Whether the folder that holds the path's last name is one, looked at through a link as
/// every name before a path's last is. A file there is ENOTDIR, and a missing name gives its
/// lookup's own error.
async fn parent_is_a_folder<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ctx: &DirContext,
    resolved: &ResolvedPath,
) -> WasmtimeResult<Result<(), Errno>> {
    let rel = resolved.rel.rsplit_once('/').map_or("", |(up, _)| up);
    // The descriptor's own folder is one, and costs the file system no call to say so.
    if rel == ctx.dir_rel {
        return Ok(Ok(()));
    }
    let guest_abs = match resolved.guest_abs.rsplit_once('/') {
        Some(("", _)) | None => "/",
        Some((up, _)) => up,
    };
    Ok(match stat_type(caller, ctx, rel, guest_abs, true).await? {
        Ok(FileType::Directory) => Ok(()),
        Ok(_) => Err(Errno::NotDir),
        Err(e) => Err(e),
    })
}

fn validate_open_access(
    state: &mut crate::state::WasiState,
    ctx: &DirContext,
    guest_abs: &str,
    open_flags: OpenFlags,
    wants_write: bool,
) -> Result<(), Errno> {
    if wants_write && !ctx.writable {
        return Err(record_mount_rofs(
            state,
            ctx.mount_idx,
            "open",
            vec![guest_abs.to_string()],
        ));
    }
    open_rights(ctx, open_flags)?;
    // Enforce max_open_files before contacting any backend provider.
    if let Some(limit) = state.max_open_files()
        && state.open_guest_fds() >= limit
    {
        return Err(Errno::Mfile);
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
async fn finalize_opened_fd<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ctx: &DirContext,
    rel_path: String,
    opened: OpenedHandle,
    folder_only: bool,
    access: AccessMode,
    req_base: u64,
    req_inh: u64,
    fd_flags: FdFlags,
    opened_fd_ptr: u32,
) -> WasmtimeResult<i32> {
    let is_dir = opened.stat.file_type == FileType::Directory;
    if folder_only && !is_dir {
        close_abandoned_handle(caller, ctx.mount_idx, ctx.mount_id, opened.handle).await;
        return Ok(Errno::NotDir.as_i32());
    }
    let write_data_bits = rights::FD_WRITE | rights::FD_ALLOCATE | rights::FD_FILESTAT_SET_SIZE;
    let type_mask = match (is_dir, ctx.writable) {
        (true, true) => rights::DIR_RW,
        (true, false) => rights::DIR_RO,
        (false, true) => rights::FILE_RW,
        (false, false) => rights::FILE_RO,
    };
    let mut eff_base = ctx.rights_inheriting & req_base & type_mask;
    if !is_dir && !access.allows_write() {
        eff_base &= !write_data_bits;
    }
    let eff_inh = ctx.rights_inheriting & req_inh;

    let new_fd = match caller.data().wasi().alloc_fd() {
        Ok(f) => f,
        Err(e) => {
            close_abandoned_handle(caller, ctx.mount_idx, ctx.mount_id, opened.handle).await;
            return Ok(e.as_i32());
        }
    };
    if let Err(e) = write_u32(caller, mem, opened_fd_ptr, new_fd, "opened_fd")? {
        close_abandoned_handle(caller, ctx.mount_idx, ctx.mount_id, opened.handle).await;
        return Ok(e.as_i32());
    }
    caller.data_mut().wasi_mut().fds.insert(
        new_fd,
        FdEntry::File {
            mount_idx: ctx.mount_idx,
            handle: opened.handle,
            ino: opened.stat.ino,
            rel_path,
            is_dir,
            removed: false,
            dirty: false,
            offset: 0,
            rights_base: eff_base,
            rights_inheriting: eff_inh,
            fd_flags,
            dir_stream: DirStreamState::new(),
        },
    );
    Ok(Errno::Success.as_i32())
}

// ---------------------------------------------------------------------------
// path_filestat_get, path_filestat_set_times, path_readlink
// ---------------------------------------------------------------------------

async fn handle_path_filestat_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    flags: u32,
    path_ptr: u32,
    path_len: u32,
    buf_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(buf_ptr, 8, "filestat")?;
    let raw_path = match read_raw_path(caller, mem, path_ptr, path_len) {
        Ok(p) => p,
        Err(e) => return Ok(e.as_i32()),
    };
    let ctx = match dir_context(caller.data().wasi(), fd) {
        Ok(c) => c,
        Err(e) => return Ok(e.as_i32()),
    };
    if (ctx.rights_base & rights::PATH_FILESTAT_GET) == 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    let resolved = match resolve_guest_path(
        &ctx.mount_guest_path,
        &ctx.dir_rel,
        &raw_path,
        &ctx.nested_mounts,
    ) {
        Ok(r) => r,
        Err(e) => return Ok(e.as_i32()),
    };
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    let follow = (flags & lookupflags::SYMLINK_FOLLOW) != 0 || resolved.trailing_slash;
    let req = FsRequest::StatPath {
        mount_id: ctx.mount_id,
        path: resolved.rel,
        follow_symlinks: follow,
    };
    let stat =
        match dispatch_fs(caller, ctx.mount_idx, req, vec![resolved.guest_abs], false).await? {
            Ok(FsReply::Stat(st)) => st,
            Ok(_) => return Ok(Errno::Io.as_i32()),
            Err(e) => return Ok(e.as_i32()),
        };
    if resolved.trailing_slash && stat.file_type != FileType::Directory {
        return Ok(Errno::NotDir.as_i32());
    }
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

#[allow(clippy::too_many_arguments)]
async fn handle_path_filestat_set_times<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    flags: u32,
    path_ptr: u32,
    path_len: u32,
    atim: u64,
    mtim: u64,
    fst_flags: u16,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (a_spec, m_spec) = match parse_time_specs(atim, mtim, fst_flags) {
        Ok(s) => s,
        Err(e) => return Ok(e.as_i32()),
    };
    let (ctx, resolved) = match resolve_dir_and_path(caller, mem, fd, path_ptr, path_len) {
        Ok(pair) => pair,
        Err(e) => return Ok(e.as_i32()),
    };
    if !ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            ctx.mount_idx,
            "set_times",
            vec![resolved.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if (ctx.rights_base & rights::PATH_FILESTAT_SET_TIMES) == 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    // The file system is handed the path without its last `/` or `.`, so it would set the times
    // of a file the path cannot name.
    if resolved.trailing_slash
        && let Err(e) = named_folder(caller, &ctx, &resolved).await?
    {
        return Ok(e.as_i32());
    }
    let follow = (flags & lookupflags::SYMLINK_FOLLOW) != 0 || resolved.trailing_slash;
    let req = FsRequest::SetTimes {
        mount_id: ctx.mount_id,
        path: Some(resolved.rel),
        handle: None,
        follow_symlinks: follow,
        atim: a_spec,
        mtim: m_spec,
    };
    match dispatch_fs(caller, ctx.mount_idx, req, vec![resolved.guest_abs], true).await? {
        Ok(_) => Ok(Errno::Success.as_i32()),
        Err(e) => Ok(e.as_i32()),
    }
}

async fn handle_path_readlink<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    path_ptr: u32,
    path_len: u32,
    buf_ptr: u32,
    buf_len: usize,
    bufused_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(bufused_ptr, 4, "bufused")?;
    let raw_path = match read_raw_path(caller, mem, path_ptr, path_len) {
        Ok(p) => p,
        Err(e) => return Ok(e.as_i32()),
    };
    let ctx = match dir_context(caller.data().wasi(), fd) {
        Ok(c) => c,
        Err(e) => return Ok(e.as_i32()),
    };
    if (ctx.rights_base & rights::PATH_READLINK) == 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    let resolved = match resolve_guest_path(
        &ctx.mount_guest_path,
        &ctx.dir_rel,
        &raw_path,
        &ctx.nested_mounts,
    ) {
        Ok(r) => r,
        Err(e) => return Ok(e.as_i32()),
    };
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    // A path that names a folder names what a link points to, never the link: a folder is no
    // link, and anything else is not the folder the path asks for.
    if resolved.trailing_slash {
        let e = match named_folder(caller, &ctx, &resolved).await? {
            Ok(()) => Errno::Inval,
            Err(e) => e,
        };
        return Ok(e.as_i32());
    }
    let req = FsRequest::Readlink {
        mount_id: ctx.mount_id,
        path: resolved.rel,
    };
    let target =
        match dispatch_fs(caller, ctx.mount_idx, req, vec![resolved.guest_abs], false).await? {
            Ok(FsReply::LinkTarget(t)) => t,
            Ok(_) => return Ok(Errno::Io.as_i32()),
            Err(e) => return Ok(e.as_i32()),
        };
    let copy_len = target.len().min(buf_len);
    if let Err(e) = write_guest_bytes(caller, mem, buf_ptr, &target.as_bytes()[..copy_len]) {
        return Ok(e.as_i32());
    }
    if let Err(e) = write_u32(caller, mem, bufused_ptr, copy_len as u32, "bufused")? {
        return Ok(e.as_i32());
    }
    Ok(Errno::Success.as_i32())
}

// ---------------------------------------------------------------------------
// Directory/file mutation handlers: mkdir, unlink, rmdir, rename, symlink, link
// ---------------------------------------------------------------------------

async fn handle_path_create_directory<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    path_ptr: u32,
    path_len: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (ctx, resolved) = match resolve_dir_and_path(caller, mem, fd, path_ptr, path_len) {
        Ok(pair) => pair,
        Err(e) => return Ok(e.as_i32()),
    };
    if !ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            ctx.mount_idx,
            "mkdir",
            vec![resolved.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if (ctx.rights_base & rights::PATH_CREATE_DIRECTORY) == 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    if resolved.rel.is_empty() {
        return Ok(Errno::Exist.as_i32());
    }
    // A last `.` or `..` names a folder that is already there, which the path joined without
    // it would otherwise create.
    if resolved.last_is_dots() {
        let e = match named_folder(caller, &ctx, &resolved).await? {
            Ok(()) => Errno::Exist,
            Err(e) => e,
        };
        return Ok(e.as_i32());
    }
    let req = FsRequest::Mkdir {
        mount_id: ctx.mount_id,
        path: resolved.rel,
    };
    match dispatch_fs(caller, ctx.mount_idx, req, vec![resolved.guest_abs], true).await? {
        Ok(_) => Ok(Errno::Success.as_i32()),
        Err(e) => Ok(e.as_i32()),
    }
}

fn blocks_nested_mount(guest_abs: &str, nested_mounts: &[String]) -> bool {
    let prefix = format!("{guest_abs}/");
    nested_mounts
        .iter()
        .any(|m| m == guest_abs || m.starts_with(&prefix))
}

async fn handle_path_unlink_file<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    path_ptr: u32,
    path_len: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (ctx, resolved) = match resolve_dir_and_path(caller, mem, fd, path_ptr, path_len) {
        Ok(pair) => pair,
        Err(e) => return Ok(e.as_i32()),
    };
    if !ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            ctx.mount_idx,
            "remove",
            vec![resolved.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if (ctx.rights_base & rights::PATH_UNLINK_FILE) == 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    // A path that names a folder is never one to unlink: a folder there is EISDIR, anything
    // else ENOTDIR, and a missing name ENOENT. A last `.` or `..` looks through a link to the
    // folder it names, but a last `/` alone looks at the name itself, so a link there is
    // ENOTDIR.
    if resolved.trailing_slash {
        let e = match is_folder(caller, &ctx, &resolved, resolved.last_is_dots()).await? {
            Ok(()) => Errno::IsDir,
            Err(e) => e,
        };
        return Ok(e.as_i32());
    }
    if resolved.rel.is_empty() {
        return Ok(Errno::IsDir.as_i32());
    }
    if blocks_nested_mount(&resolved.guest_abs, &ctx.nested_mounts) {
        return Ok(Errno::Busy.as_i32());
    }
    let removed_rel = resolved.rel.clone();
    let req = FsRequest::Remove {
        mount_id: ctx.mount_id,
        path: resolved.rel,
    };
    match dispatch_fs(caller, ctx.mount_idx, req, vec![resolved.guest_abs], true).await? {
        Ok(_) => {
            caller
                .data_mut()
                .wasi_mut()
                .mark_fds_removed(ctx.mount_idx, &removed_rel);
            Ok(Errno::Success.as_i32())
        }
        Err(e) => Ok(e.as_i32()),
    }
}

async fn handle_path_remove_directory<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    fd: u32,
    path_ptr: u32,
    path_len: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (ctx, resolved) = match resolve_dir_and_path(caller, mem, fd, path_ptr, path_len) {
        Ok(pair) => pair,
        Err(e) => return Ok(e.as_i32()),
    };
    if !ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            ctx.mount_idx,
            "rmdir",
            vec![resolved.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if (ctx.rights_base & rights::PATH_REMOVE_DIRECTORY) == 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    // A folder cannot remove itself through its own `.`, which the path joined without it
    // would otherwise remove. This holds at the mount's own root as anywhere else. A last `..`
    // names a folder that holds the one the path climbed out of, so it is never empty.
    if resolved.last_is_dots() {
        let e = match named_folder(caller, &ctx, &resolved).await? {
            Ok(()) if resolved.last_is_dot => Errno::Inval,
            Ok(()) => Errno::NotEmpty,
            Err(e) => e,
        };
        return Ok(e.as_i32());
    }
    if resolved.rel.is_empty() || blocks_nested_mount(&resolved.guest_abs, &ctx.nested_mounts) {
        return Ok(Errno::Busy.as_i32());
    }
    let removed_rel = resolved.rel.clone();
    let req = FsRequest::Rmdir {
        mount_id: ctx.mount_id,
        path: resolved.rel,
    };
    match dispatch_fs(caller, ctx.mount_idx, req, vec![resolved.guest_abs], true).await? {
        Ok(_) => {
            caller
                .data_mut()
                .wasi_mut()
                .mark_fds_removed(ctx.mount_idx, &removed_rel);
            Ok(Errno::Success.as_i32())
        }
        Err(e) => Ok(e.as_i32()),
    }
}

async fn handle_path_rename<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    old_fd: u32,
    old_ptr: u32,
    old_len: u32,
    new_fd: u32,
    new_ptr: u32,
    new_len: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (old_ctx, old_res, new_ctx, new_res) = match resolve_pair_paths(
        caller, mem, old_fd, old_ptr, old_len, new_fd, new_ptr, new_len,
    ) {
        Ok(quad) => quad,
        Err(e) => return Ok(e.as_i32()),
    };
    if !old_ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            old_ctx.mount_idx,
            "rename",
            vec![old_res.guest_abs, new_res.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if !new_ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            new_ctx.mount_idx,
            "rename",
            vec![old_res.guest_abs, new_res.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if old_ctx.mount_idx != new_ctx.mount_idx {
        return Ok(Errno::Xdev.as_i32());
    }
    if (old_ctx.rights_base & rights::PATH_RENAME_SOURCE) == 0
        || (new_ctx.rights_base & rights::PATH_RENAME_TARGET) == 0
    {
        return Ok(Errno::NotCapable.as_i32());
    }
    let old_res = match walk_climbs(caller, &old_ctx, old_res).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    let new_res = match walk_climbs(caller, &new_ctx, new_res).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    if old_res.rel.is_empty()
        || new_res.rel.is_empty()
        || blocks_nested_mount(&old_res.guest_abs, &old_ctx.nested_mounts)
        || blocks_nested_mount(&new_res.guest_abs, &new_ctx.nested_mounts)
    {
        return Ok(Errno::Busy.as_i32());
    }
    // A folder named by its own `.`, or by a `..` out of a folder in it, is in use as the
    // path's folder, so it is neither moved nor replaced. A side that names no folder says so
    // first.
    if old_res.last_is_dots() || new_res.last_is_dots() {
        for (ctx, res) in [(&old_ctx, &old_res), (&new_ctx, &new_res)] {
            if res.last_is_dots()
                && let Err(e) = named_folder(caller, ctx, res).await?
            {
                return Ok(e.as_i32());
            }
        }
        return Ok(Errno::Busy.as_i32());
    }
    if new_res.rel.starts_with(&format!("{}/", old_res.rel)) {
        return Ok(Errno::Inval.as_i32());
    }
    if let Err(e) = validate_rename_source(caller, &old_ctx, &old_res, &new_res).await? {
        return Ok(e.as_i32());
    }
    let req = FsRequest::Rename {
        mount_id: old_ctx.mount_id,
        old_path: old_res.rel.clone(),
        new_path: new_res.rel.clone(),
    };
    match dispatch_fs(
        caller,
        old_ctx.mount_idx,
        req,
        vec![old_res.guest_abs, new_res.guest_abs],
        true,
    )
    .await?
    {
        Ok(_) => {
            caller.data_mut().wasi_mut().update_fds_after_rename(
                old_ctx.mount_idx,
                &old_res.rel,
                &new_res.rel,
            );
            Ok(Errno::Success.as_i32())
        }
        Err(e) => Ok(e.as_i32()),
    }
}

#[allow(clippy::too_many_arguments)]
fn resolve_pair_paths<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    mem: Memory,
    old_fd: u32,
    old_ptr: u32,
    old_len: u32,
    new_fd: u32,
    new_ptr: u32,
    new_len: u32,
) -> Result<(DirContext, ResolvedPath, DirContext, ResolvedPath), Errno> {
    let raw_old = read_raw_path(caller, mem, old_ptr, old_len)?;
    let raw_new = read_raw_path(caller, mem, new_ptr, new_len)?;
    let old_ctx = dir_context(caller.data().wasi(), old_fd)?;
    let new_ctx = dir_context(caller.data().wasi(), new_fd)?;
    let old_res = resolve_guest_path(
        &old_ctx.mount_guest_path,
        &old_ctx.dir_rel,
        &raw_old,
        &old_ctx.nested_mounts,
    )?;
    let new_res = resolve_guest_path(
        &new_ctx.mount_guest_path,
        &new_ctx.dir_rel,
        &raw_new,
        &new_ctx.nested_mounts,
    )?;
    Ok((old_ctx, old_res, new_ctx, new_res))
}

async fn validate_rename_source<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    old_ctx: &DirContext,
    old_res: &ResolvedPath,
    new_res: &ResolvedPath,
) -> WasmtimeResult<Result<(), Errno>> {
    let need_trailing_check = old_res.trailing_slash || new_res.trailing_slash;
    let is_inline = matches!(
        caller.data().wasi().mounts[old_ctx.mount_idx].backend,
        MountBackend::Inline(_)
    );
    let may_grow = new_res.guest_abs.len() > old_res.guest_abs.len()
        && (is_inline || new_res.guest_abs.len() >= 256);
    if !need_trailing_check && !may_grow {
        return Ok(Ok(()));
    }
    let src_stat = match dispatch_fs(
        caller,
        old_ctx.mount_idx,
        FsRequest::StatPath {
            mount_id: old_ctx.mount_id,
            path: old_res.rel.clone(),
            follow_symlinks: false,
        },
        vec![old_res.guest_abs.clone()],
        false,
    )
    .await?
    {
        Ok(FsReply::Stat(st)) => st,
        Ok(_) => return Ok(Err(Errno::Io)),
        Err(e) => return Ok(Err(e)),
    };
    if need_trailing_check && src_stat.file_type != FileType::Directory {
        return Ok(Err(Errno::NotDir));
    }
    if may_grow && src_stat.file_type == FileType::Directory {
        if new_res.rel.starts_with(&format!("{}/", old_res.rel)) {
            return Ok(Err(Errno::Inval));
        }
        return check_rename_tree_lengths(
            caller,
            old_ctx.mount_idx,
            old_ctx.mount_id,
            &old_ctx.mount_guest_path,
            &old_res.rel,
            &new_res.rel,
        )
        .await;
    }
    Ok(Ok(()))
}

async fn check_rename_tree_lengths<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    mount_id: u32,
    mount_guest_path: &str,
    old_rel: &str,
    new_rel: &str,
) -> WasmtimeResult<Result<(), Errno>> {
    let mut stack: Vec<(String, usize)> = vec![(old_rel.to_string(), 0usize)];
    while let Some((cur_rel, cur_suffix_len)) = stack.pop() {
        caller.data().check_interrupted()?;
        let open_req = FsRequest::Open {
            mount_id,
            path: cur_rel.clone(),
            folder_only: true,
            follow_symlinks: false,
            open_flags: OpenFlags::default(),
            access: AccessMode::ReadOnly,
            fd_flags: FdFlags::default(),
        };
        let opened =
            match dispatch_fs(caller, mount_idx, open_req, vec![cur_rel.clone()], true).await? {
                Ok(FsReply::Opened(o)) => o,
                Ok(_) => return Ok(Err(Errno::Io)),
                Err(e) => return Ok(Err(e)),
            };
        let scan_res = scan_rename_dir(
            caller,
            mount_idx,
            mount_id,
            opened.handle,
            mount_guest_path,
            &cur_rel,
            new_rel,
            cur_suffix_len,
            &mut stack,
        )
        .await;
        close_abandoned_handle(caller, mount_idx, mount_id, opened.handle).await;
        match scan_res? {
            Ok(()) => {}
            Err(e) => return Ok(Err(e)),
        }
    }
    Ok(Ok(()))
}

#[allow(clippy::too_many_arguments)]
async fn scan_rename_dir<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mount_idx: usize,
    mount_id: u32,
    handle: FsHandle,
    mount_guest_path: &str,
    cur_rel: &str,
    new_rel: &str,
    cur_suffix_len: usize,
    stack: &mut Vec<(String, usize)>,
) -> WasmtimeResult<Result<(), Errno>> {
    let mut cursor: Option<String> = None;
    loop {
        caller.data().check_interrupted()?;
        let req = FsRequest::ReaddirPage {
            mount_id,
            handle,
            cursor: cursor.clone(),
            max_entries: READDIR_PAGE_SIZE,
        };
        let page =
            match dispatch_fs(caller, mount_idx, req, vec![cur_rel.to_string()], true).await? {
                Ok(FsReply::DirPage(p)) => p,
                Ok(_) => return Ok(Err(Errno::Io)),
                Err(e) => return Ok(Err(e)),
            };
        for entry in page.entries {
            let child_suffix_len = cur_suffix_len.saturating_add(1 + entry.name.len());
            if let Err(e) =
                check_rename_descendant_length(mount_guest_path, new_rel, child_suffix_len)
            {
                return Ok(Err(e));
            }
            if entry.file_type == FileType::Directory {
                stack.push((format!("{cur_rel}/{}", entry.name), child_suffix_len));
            }
        }
        match page.next_cursor {
            Some(nc) => cursor = Some(nc),
            None => return Ok(Ok(())),
        }
    }
}

async fn handle_path_symlink<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    old_ptr: u32,
    old_len: u32,
    fd: u32,
    new_ptr: u32,
    new_len: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let raw_target = match read_raw_path(caller, mem, old_ptr, old_len) {
        Ok(p) => p,
        Err(e) => return Ok(e.as_i32()),
    };
    let target = match std::str::from_utf8(&raw_target) {
        Ok(s) if !s.is_empty() && !s.contains('\0') => s.to_string(),
        Ok(_) => return Ok(Errno::Inval.as_i32()),
        Err(_) => return Ok(Errno::Ilseq.as_i32()),
    };
    let (ctx, resolved) = match resolve_dir_and_path(caller, mem, fd, new_ptr, new_len) {
        Ok(pair) => pair,
        Err(e) => return Ok(e.as_i32()),
    };
    if !ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            ctx.mount_idx,
            "symlink",
            vec![resolved.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if (ctx.rights_base & rights::PATH_SYMLINK) == 0 {
        return Ok(Errno::NotCapable.as_i32());
    }
    let resolved = match walk_climbs(caller, &ctx, resolved).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    if resolved.trailing_slash {
        return Ok(new_name_naming_a_folder(caller, &ctx, &resolved)
            .await?
            .as_i32());
    }
    if resolved.rel.is_empty() {
        return Ok(Errno::Exist.as_i32());
    }
    let req = FsRequest::Symlink {
        mount_id: ctx.mount_id,
        target,
        link_path: resolved.rel,
    };
    match dispatch_fs(caller, ctx.mount_idx, req, vec![resolved.guest_abs], true).await? {
        Ok(_) => Ok(Errno::Success.as_i32()),
        Err(e) => Ok(e.as_i32()),
    }
}

#[allow(clippy::too_many_arguments)]
async fn handle_path_link<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    old_fd: u32,
    old_flags: u32,
    old_ptr: u32,
    old_len: u32,
    new_fd: u32,
    new_ptr: u32,
    new_len: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (old_ctx, old_res, new_ctx, new_res) = match resolve_pair_paths(
        caller, mem, old_fd, old_ptr, old_len, new_fd, new_ptr, new_len,
    ) {
        Ok(quad) => quad,
        Err(e) => return Ok(e.as_i32()),
    };
    if !old_ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            old_ctx.mount_idx,
            "link",
            vec![old_res.guest_abs, new_res.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if !new_ctx.writable {
        let e = record_mount_rofs(
            caller.data_mut().wasi_mut(),
            new_ctx.mount_idx,
            "link",
            vec![old_res.guest_abs, new_res.guest_abs],
        );
        return Ok(e.as_i32());
    }
    if old_ctx.mount_idx != new_ctx.mount_idx {
        return Ok(Errno::Xdev.as_i32());
    }
    if (old_ctx.rights_base & rights::PATH_LINK_SOURCE) == 0
        || (new_ctx.rights_base & rights::PATH_LINK_TARGET) == 0
    {
        return Ok(Errno::NotCapable.as_i32());
    }
    let old_res = match walk_climbs(caller, &old_ctx, old_res).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    let new_res = match walk_climbs(caller, &new_ctx, new_res).await? {
        Ok(walked) => walked,
        Err(e) => return Ok(e.as_i32()),
    };
    // The old name is looked up first, through a link when its path names a folder. A folder
    // is never linked, but a new name that cannot be made says so first.
    let old_is_folder = old_res.trailing_slash
        && match named_folder(caller, &old_ctx, &old_res).await? {
            Ok(()) => true,
            Err(e) => return Ok(e.as_i32()),
        };
    if new_res.trailing_slash {
        return Ok(new_name_naming_a_folder(caller, &new_ctx, &new_res)
            .await?
            .as_i32());
    }
    if old_is_folder {
        return Ok(Errno::Perm.as_i32());
    }
    let req = FsRequest::Link {
        mount_id: old_ctx.mount_id,
        old_path: old_res.rel,
        new_path: new_res.rel,
        follow_symlinks: (old_flags & lookupflags::SYMLINK_FOLLOW) != 0,
    };
    match dispatch_fs(
        caller,
        old_ctx.mount_idx,
        req,
        vec![old_res.guest_abs, new_res.guest_abs],
        true,
    )
    .await?
    {
        Ok(_) => Ok(Errno::Success.as_i32()),
        Err(e) => Ok(e.as_i32()),
    }
}
