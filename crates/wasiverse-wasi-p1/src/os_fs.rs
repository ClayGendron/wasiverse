#![forbid(unsafe_code)]
//! Capability-confined host directory backend (`HostDirFs`) backed by `cap-std`.

use crate::fs::{
    AccessMode, FdFlags, FsError, FsHandle, HandleFs, OpenFlags, OpenedHandle, TimeSpec,
    WriteTarget,
};
use crate::types::{DirEntry, DirPage, Errno, FileStat, FileType};
#[cfg(unix)]
use crate::{UnixOpenKind, unix_open_flags};
#[cfg(windows)]
use cap_primitives::fs::_WindowsByHandle;
use cap_std::ambient_authority;
#[cfg(any(unix, windows))]
use cap_std::fs::OpenOptionsExt;
use cap_std::fs::{Dir, Metadata, OpenOptions};
use std::collections::BTreeMap;
use std::fs::{File as StdFile, FileTimes};
use std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MAX_SYMLINK_DEPTH: usize = 40;

#[cfg(windows)]
const WIN_FILE_WRITE_ATTRIBUTES: u32 = 0x0100;
#[cfg(windows)]
const WIN_FILE_FLAG_BACKUP_SEMANTICS: u32 = 0x0200_0000;

struct HostFileHandle {
    file: Mutex<StdFile>,
    writable: bool,
    append: Mutex<bool>,
}

struct HostDirHandle {
    dir: Mutex<Dir>,
    cached_entries: Mutex<Option<Vec<DirEntry>>>,
}

#[derive(Clone)]
enum OpenHostHandle {
    File(Arc<HostFileHandle>),
    Dir(Arc<HostDirHandle>),
}

struct HostHandleTable {
    next_handle: FsHandle,
    handles: BTreeMap<FsHandle, OpenHostHandle>,
}

/// Capability-confined host directory mount implementing `HandleFs`.
pub struct HostDirFs {
    root: Dir,
    writable: bool,
    hidden: Option<HiddenNames>,
    handles: Mutex<HostHandleTable>,
}

/// The start, in lower case, of the names a mount hides.
struct HiddenNames(String);

impl HiddenNames {
    fn hides(&self, name: &str) -> bool {
        let name = name.to_lowercase();
        name.starts_with(&self.0) || (cfg!(windows) && self.is_short_name(&name))
    }

    /// Whether `name`, in lower case, could be the second, short name Windows keeps for a hidden
    /// one: its first six letters, or its first two and four digits of a hash, then `~` and a
    /// number.
    fn is_short_name(&self, name: &str) -> bool {
        let Some((stem, number)) = name.split_once('~') else {
            return false;
        };
        let start = |n: usize| self.0.chars().take(n).collect::<String>();
        !number.is_empty()
            && number.chars().all(|c| c.is_ascii_digit())
            && (stem == start(6)
                || (stem.len() == 6
                    && stem.starts_with(&start(2))
                    && stem[2..].chars().all(|c| c.is_ascii_hexdigit())))
    }
}

impl HostDirFs {
    /// Wrap an already-opened capability directory handle.
    pub fn from_dir(dir: Dir, writable: bool) -> Self {
        Self {
            root: dir,
            writable,
            hidden: None,
            handles: Mutex::new(HostHandleTable {
                next_handle: 1,
                handles: BTreeMap::new(),
            }),
        }
    }

    /// Open a host directory path as a capability-confined root.
    pub fn open_ambient(path: &Path, writable: bool) -> Result<Self, FsError> {
        let dir = Dir::open_ambient_dir(path, ambient_authority()).map_err(io_error_to_fs_error)?;
        Ok(Self::from_dir(dir, writable))
    }

    /// Return the OS file identity `(device, inode)` of the already-opened root directory handle.
    pub fn root_identity(&self) -> Result<(u64, u64), FsError> {
        let meta = self.root.dir_metadata().map_err(io_error_to_fs_error)?;
        let stat = cap_metadata_to_stat(&meta);
        Ok((stat.dev, stat.ino))
    }

    pub fn into_arc(self) -> Arc<dyn HandleFs> {
        Arc::new(self)
    }

    /// Hide every file and folder whose name starts with `prefix`, in any case, wherever it is
    /// below the root. A path to one, or to anything inside one, finds nothing, and no listing
    /// names one. A hidden name reached through a link is hidden too.
    pub fn hiding(mut self, prefix: &str) -> Self {
        self.hidden = Some(HiddenNames(prefix.to_lowercase()));
        self
    }

    /// Refuse `path` as missing where it reaches a hidden name. `follow` says whether a link at
    /// its last name is followed.
    fn check_not_hidden(&self, path: &str, follow: bool) -> Result<(), FsError> {
        let Some(hidden) = &self.hidden else {
            return Ok(());
        };
        let reaches = |path: &Path| {
            path.components()
                .any(|part| hidden.hides(&part.as_os_str().to_string_lossy()))
        };
        // Where the links on the way lead is looked at too. A path that leads nowhere is left to
        // the call itself, which gives its own error.
        let followed = match path.rsplit_once('/') {
            _ if follow => path,
            Some((folder, _)) => folder,
            None => "",
        };
        let leads_to_one = !followed.is_empty()
            && self
                .root
                .canonicalize(followed)
                .is_ok_and(|real| reaches(&real));
        if leads_to_one || reaches(Path::new(path)) {
            return Err(FsError::errno(Errno::NoEnt));
        }
        Ok(())
    }

    fn insert_handle(&self, entry: OpenHostHandle) -> FsHandle {
        let mut guard = self.handles.lock().unwrap();
        let handle = guard.next_handle;
        guard.next_handle += 1;
        guard.handles.insert(handle, entry);
        handle
    }

    /// The open handle numbered `handle`. The table is locked for the look alone.
    fn handle(&self, handle: FsHandle) -> Result<OpenHostHandle, FsError> {
        let guard = self.handles.lock().unwrap();
        let entry = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        Ok(entry.clone())
    }

    /// The open file numbered `handle`, for a call that a folder's handle does not take.
    fn file_handle(&self, handle: FsHandle) -> Result<Arc<HostFileHandle>, FsError> {
        match self.handle(handle)? {
            OpenHostHandle::File(f) => Ok(f),
            OpenHostHandle::Dir(_) => Err(FsError::errno(Errno::IsDir)),
        }
    }

    /// Open the folder at `path`, the root itself for an empty path.
    fn open_dir(&self, path: &str) -> Result<Dir, FsError> {
        let dir = if path.is_empty() {
            self.root.try_clone()
        } else {
            self.root.open_dir(path)
        };
        dir.map_err(io_error_to_fs_error)
    }

    fn open_directory_handle(
        &self,
        path: &str,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Result<OpenedHandle, FsError> {
        if open_flags.create && open_flags.exclusive {
            return Err(FsError::errno(Errno::Exist));
        }
        if access.allows_write() || open_flags.truncate || fd_flags.append {
            return Err(FsError::errno(Errno::IsDir));
        }
        let dir = self.open_dir(path)?;
        let meta = dir.dir_metadata().map_err(io_error_to_fs_error)?;
        let stat = cap_metadata_to_stat(&meta);
        let handle = self.insert_handle(OpenHostHandle::Dir(Arc::new(HostDirHandle {
            dir: Mutex::new(dir),
            cached_entries: Mutex::new(None),
        })));
        Ok(OpenedHandle { handle, stat })
    }

    /// Resolve a symlink chain confined inside `self.root` so `link(..., follow_symlinks=true)`
    /// targets the referenced file without leaving the mount.
    fn resolve_symlink_within_root(&self, path: &str) -> Result<String, FsError> {
        let mut cur = path.to_string();
        for _ in 0..MAX_SYMLINK_DEPTH {
            let meta = self
                .root
                .symlink_metadata(&cur)
                .map_err(io_error_to_fs_error)?;
            if !meta.is_symlink() {
                return Ok(cur);
            }
            let target = self
                .root
                .read_link_contents(&cur)
                .map_err(io_error_to_fs_error)?;
            let target_str = target
                .into_os_string()
                .into_string()
                .map_err(|_| FsError::errno(Errno::Ilseq))?;
            if target_str.starts_with('/') || target_str.contains('\\') {
                return Err(FsError::errno(Errno::Perm));
            }
            cur = join_relative_within_root(&cur, &target_str)?;
        }
        Err(FsError::errno(Errno::Loop))
    }

    fn set_dir_times_on_dir(dir: &Dir, times: FileTimes) -> Result<(), FsError> {
        #[cfg(unix)]
        {
            let mut opts = OpenOptions::new();
            opts.read(true);
            opts.custom_flags(unix_open_flags(UnixOpenKind::GrantedDirTimes));
            let cap_file = dir.open_with(".", &opts).map_err(io_error_to_fs_error)?;
            cap_file
                .into_std()
                .set_times(times)
                .map_err(io_error_to_fs_error)
        }
        #[cfg(windows)]
        {
            set_windows_dir_times(dir, ".", times)
        }
    }

    fn set_dir_times_by_path(&self, path: &str, times: FileTimes) -> Result<(), FsError> {
        Self::set_dir_times_on_dir(&self.open_dir(path)?, times)
    }
}

impl HandleFs for HostDirFs {
    fn open(
        &self,
        path: &str,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Result<OpenedHandle, FsError> {
        check_host_path(path)?;
        self.check_not_hidden(path, follow_symlinks)?;
        let needs_write =
            access.allows_write() || open_flags.create || open_flags.truncate || fd_flags.append;
        if needs_write && !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }

        if path.is_empty() {
            return self.open_directory_handle(path, open_flags, access, fd_flags);
        }

        // Pre-open type inspection rejects FIFOs, sockets, and device nodes before calling open
        // and routes directories through capability-checked `open_dir`.
        match self.root.symlink_metadata(path) {
            Ok(sym_meta) => {
                if open_flags.create && open_flags.exclusive {
                    return Err(FsError::errno(Errno::Exist));
                }
                if sym_meta.is_symlink() {
                    if !follow_symlinks {
                        return Err(FsError::errno(Errno::Loop));
                    }
                    match self.root.metadata(path) {
                        Ok(target_meta) => {
                            if target_meta.is_dir() {
                                return self
                                    .open_directory_handle(path, open_flags, access, fd_flags);
                            }
                            if !target_meta.is_file() {
                                return Err(FsError::errno(Errno::Nxio));
                            }
                        }
                        Err(e) if e.kind() == ErrorKind::NotFound => {
                            if !open_flags.create || folder_only {
                                return Err(FsError::errno(Errno::NoEnt));
                            }
                        }
                        Err(e) => return Err(io_error_to_fs_error(e)),
                    }
                } else if sym_meta.is_dir() {
                    return self.open_directory_handle(path, open_flags, access, fd_flags);
                } else if !sym_meta.is_file() {
                    return Err(FsError::errno(Errno::Nxio));
                }
            }
            Err(e) if e.kind() == ErrorKind::NotFound => {
                if !open_flags.create || folder_only {
                    return Err(FsError::errno(Errno::NoEnt));
                }
            }
            Err(e) => return Err(io_error_to_fs_error(e)),
        }

        if folder_only {
            return Err(FsError::errno(Errno::NotDir));
        }

        let mut opts = OpenOptions::new();
        let handle_writable = access.allows_write() || fd_flags.append;
        opts.read(access.allows_read() || !handle_writable);
        opts.write(handle_writable || open_flags.create || open_flags.truncate);
        if open_flags.create && open_flags.exclusive {
            opts.create_new(true);
        } else {
            opts.create(open_flags.create);
        }
        opts.truncate(open_flags.truncate);

        #[cfg(unix)]
        {
            opts.custom_flags(unix_open_flags(UnixOpenKind::GrantedFile {
                follow_symlinks,
            }));
        }

        let cap_file = self
            .root
            .open_with(path, &opts)
            .map_err(io_error_to_fs_error)?;
        let std_file = cap_file.into_std();

        // Post-open verification closes any TOCTOU window against non-regular files.
        let meta = std_file.metadata().map_err(io_error_to_fs_error)?;
        if meta.is_dir() {
            return Err(FsError::errno(Errno::IsDir));
        }
        if !meta.is_file() {
            return Err(FsError::errno(Errno::Nxio));
        }

        // The open itself cannot ask to append, since one that also empties the file may not.
        if fd_flags.append {
            set_appends(&std_file, true)?;
        }

        let stat = std_file_to_stat(&std_file, &meta)?;
        let handle = self.insert_handle(OpenHostHandle::File(Arc::new(HostFileHandle {
            file: Mutex::new(std_file),
            writable: handle_writable,
            append: Mutex::new(fd_flags.append),
        })));
        Ok(OpenedHandle { handle, stat })
    }

    fn read_at(&self, handle: FsHandle, offset: u64, max_bytes: usize) -> Result<Vec<u8>, FsError> {
        let fh = self.file_handle(handle)?;
        if max_bytes == 0 {
            return Ok(Vec::new());
        }
        let mut file = fh.file.lock().unwrap();
        file.seek(SeekFrom::Start(offset))
            .map_err(io_error_to_fs_error)?;
        let mut buf = vec![0u8; max_bytes];
        let mut filled = 0usize;
        while filled < max_bytes {
            match file.read(&mut buf[filled..]) {
                Ok(0) => break,
                Ok(n) => filled += n,
                Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) => return Err(io_error_to_fs_error(e)),
            }
        }
        buf.truncate(filled);
        Ok(buf)
    }

    fn write(&self, handle: FsHandle, target: WriteTarget, data: &[u8]) -> Result<u64, FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        let fh = self.file_handle(handle)?;
        if !fh.writable {
            return Err(FsError::errno(Errno::Badf));
        }
        let append = *fh.append.lock().unwrap();
        let mut file = fh.file.lock().unwrap();
        match target {
            WriteTarget::At(off) if !append => {
                file.seek(SeekFrom::Start(off))
                    .map_err(io_error_to_fs_error)?;
                file.write_all(data)
            }
            _ => append_all(&mut file, data),
        }
        .map_err(io_error_to_fs_error)?;
        Ok(data.len() as u64)
    }

    fn set_size(&self, handle: FsHandle, size: u64) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        let fh = self.file_handle(handle)?;
        if !fh.writable {
            return Err(FsError::errno(Errno::Badf));
        }
        let file = fh.file.lock().unwrap();
        file.set_len(size).map_err(io_error_to_fs_error)?;
        Ok(())
    }

    fn set_flags(&self, handle: FsHandle, fd_flags: FdFlags) -> Result<(), FsError> {
        if let OpenHostHandle::File(f) = self.handle(handle)? {
            let mut append = f.append.lock().unwrap();
            set_appends(&f.file.lock().unwrap(), fd_flags.append)?;
            *append = fd_flags.append;
        }
        Ok(())
    }

    fn stat_handle(&self, handle: FsHandle) -> Result<FileStat, FsError> {
        match self.handle(handle)? {
            OpenHostHandle::File(f) => {
                let file = f.file.lock().unwrap();
                let meta = file.metadata().map_err(io_error_to_fs_error)?;
                std_file_to_stat(&file, &meta)
            }
            OpenHostHandle::Dir(d) => {
                let dir = d.dir.lock().unwrap();
                let meta = dir.dir_metadata().map_err(io_error_to_fs_error)?;
                Ok(cap_metadata_to_stat(&meta))
            }
        }
    }

    fn sync(&self, handle: FsHandle, data_only: bool) -> Result<(), FsError> {
        if let OpenHostHandle::File(f) = self.handle(handle)? {
            let file = f.file.lock().unwrap();
            if data_only {
                file.sync_data().map_err(io_error_to_fs_error)?;
            } else {
                file.sync_all().map_err(io_error_to_fs_error)?;
            }
        }
        Ok(())
    }

    fn close(&self, handle: FsHandle, _commit: bool) -> Result<(), FsError> {
        let mut guard = self.handles.lock().unwrap();
        guard.handles.remove(&handle).ok_or(Errno::Badf)?;
        Ok(())
    }

    fn readdir_page(
        &self,
        handle: FsHandle,
        cursor: Option<&str>,
        max_entries: usize,
    ) -> Result<DirPage, FsError> {
        let dh = match self.handle(handle)? {
            OpenHostHandle::Dir(d) => d,
            OpenHostHandle::File(_) => return Err(FsError::errno(Errno::NotDir)),
        };

        let mut cached = dh.cached_entries.lock().unwrap();
        if cursor.is_none() || cached.is_none() {
            let dir = dh.dir.lock().unwrap();
            let read_dir = dir.entries().map_err(io_error_to_fs_error)?;
            let mut all: Vec<DirEntry> = Vec::new();
            for item in read_dir {
                let entry = item.map_err(io_error_to_fs_error)?;
                let name_os = entry.file_name();
                let Some(name) = name_os.to_str() else {
                    continue;
                };
                if self
                    .hidden
                    .as_ref()
                    .is_some_and(|hidden| hidden.hides(name))
                {
                    continue;
                }
                let file_type = match entry.file_type() {
                    Ok(ft) => cap_file_type_to_wasi(&ft),
                    Err(_) => FileType::Unknown,
                };
                let ino = entry
                    .metadata()
                    .ok()
                    .map(|m| cap_metadata_ino(&m, name))
                    .unwrap_or_else(|| fallback_ino(name));
                all.push(DirEntry {
                    name: name.to_string(),
                    file_type,
                    ino,
                });
            }
            all.sort_by(|a, b| a.name.cmp(&b.name));
            *cached = Some(all);
        }

        let all = cached.as_ref().unwrap();
        let start = match cursor {
            None => 0,
            Some(c) => all.partition_point(|e| e.name.as_str() <= c),
        };
        let take = max_entries.max(1);
        let end = all.len().min(start + take);
        let next_cursor = if end < all.len() {
            all.get(end - 1).map(|e| e.name.clone())
        } else {
            None
        };
        Ok(DirPage {
            entries: all[start..end].to_vec(),
            next_cursor,
        })
    }

    fn stat_path(&self, path: &str, follow_symlinks: bool) -> Result<FileStat, FsError> {
        check_host_path(path)?;
        self.check_not_hidden(path, follow_symlinks)?;
        let meta = if path.is_empty() {
            self.root.dir_metadata().map_err(io_error_to_fs_error)?
        } else if follow_symlinks {
            self.root.metadata(path).map_err(io_error_to_fs_error)?
        } else {
            self.root
                .symlink_metadata(path)
                .map_err(io_error_to_fs_error)?
        };
        Ok(cap_metadata_to_stat(&meta))
    }

    fn mkdir(&self, path: &str) -> Result<(), FsError> {
        check_host_path(path)?;
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if path.is_empty() {
            return Err(FsError::errno(Errno::Exist));
        }
        self.root.create_dir(path).map_err(io_error_to_fs_error)
    }

    fn unlink(&self, path: &str) -> Result<(), FsError> {
        check_host_path(path)?;
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if path.is_empty() {
            return Err(FsError::errno(Errno::IsDir));
        }
        match self.root.remove_file(path) {
            Ok(()) => Ok(()),
            Err(e) => {
                if let Ok(meta) = self.root.symlink_metadata(path)
                    && meta.is_dir()
                {
                    return Err(FsError::errno(Errno::IsDir));
                }
                Err(io_error_to_fs_error(e))
            }
        }
    }

    fn rmdir(&self, path: &str) -> Result<(), FsError> {
        check_host_path(path)?;
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if path.is_empty() {
            return Err(FsError::errno(Errno::Busy));
        }
        self.root.remove_dir(path).map_err(io_error_to_fs_error)
    }

    fn rename(&self, old_path: &str, new_path: &str) -> Result<(), FsError> {
        check_host_path(old_path)?;
        check_host_path(new_path)?;
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if old_path.is_empty() || new_path.is_empty() {
            return Err(FsError::errno(Errno::Busy));
        }
        self.root
            .rename(old_path, &self.root, new_path)
            .map_err(io_error_to_fs_error)
    }

    fn set_times(
        &self,
        path: Option<&str>,
        handle: Option<FsHandle>,
        follow_symlinks: bool,
        atim: TimeSpec,
        mtim: TimeSpec,
    ) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        let when = |spec| match spec {
            TimeSpec::Omit => None,
            TimeSpec::Now => Some(SystemTime::now()),
            TimeSpec::TimestampNs(ns) => Some(UNIX_EPOCH + Duration::from_nanos(ns)),
        };
        let mut times = FileTimes::new();
        if let Some(at) = when(atim) {
            times = times.set_accessed(at);
        }
        if let Some(at) = when(mtim) {
            times = times.set_modified(at);
        }

        if let Some(h) = handle {
            return match self.handle(h)? {
                OpenHostHandle::File(fh) => {
                    let file = fh.file.lock().unwrap();
                    file.set_times(times).map_err(io_error_to_fs_error)
                }
                OpenHostHandle::Dir(dh) => {
                    let dir = dh.dir.lock().unwrap();
                    Self::set_dir_times_on_dir(&dir, times)
                }
            };
        }

        let Some(p) = path else {
            return Err(FsError::errno(Errno::Inval));
        };
        check_host_path(p)?;
        if p.is_empty() {
            return self.set_dir_times_by_path("", times);
        }
        let mut meta = self
            .root
            .symlink_metadata(p)
            .map_err(io_error_to_fs_error)?;
        if meta.is_symlink() {
            if !follow_symlinks {
                return Err(FsError::errno(Errno::Loop));
            }
            meta = self.root.metadata(p).map_err(io_error_to_fs_error)?;
        }
        if meta.is_dir() {
            return self.set_dir_times_by_path(p, times);
        }
        if !meta.is_file() {
            return Err(FsError::errno(Errno::Nxio));
        }

        let mut opts = OpenOptions::new();
        opts.write(true);
        #[cfg(unix)]
        {
            opts.custom_flags(unix_open_flags(UnixOpenKind::GrantedFile {
                follow_symlinks,
            }));
        }
        let cap_file = self
            .root
            .open_with(p, &opts)
            .map_err(io_error_to_fs_error)?;
        let std_file = cap_file.into_std();
        let meta = std_file.metadata().map_err(io_error_to_fs_error)?;
        if !meta.is_file() {
            return Err(FsError::errno(Errno::Nxio));
        }
        std_file.set_times(times).map_err(io_error_to_fs_error)
    }

    fn readlink(&self, path: &str) -> Result<String, FsError> {
        check_host_path(path)?;
        self.check_not_hidden(path, false)?;
        if path.is_empty() {
            return Err(FsError::errno(Errno::Inval));
        }
        let target = self
            .root
            .read_link_contents(path)
            .map_err(io_error_to_fs_error)?;
        target
            .into_os_string()
            .into_string()
            .map_err(|_| FsError::errno(Errno::Ilseq))
    }

    fn symlink(&self, target: &str, link_path: &str) -> Result<(), FsError> {
        check_host_path(link_path)?;
        check_host_path(target)?;
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if target.starts_with('/') {
            return Err(FsError::errno(Errno::Perm));
        }
        if link_path.is_empty() {
            return Err(FsError::errno(Errno::Exist));
        }
        #[cfg(not(windows))]
        {
            self.root
                .symlink_contents(target, link_path)
                .map_err(io_error_to_fs_error)
        }
        #[cfg(windows)]
        {
            let is_dir_target = join_relative_within_root(link_path, target)
                .ok()
                .and_then(|resolved| self.root.metadata(&resolved).ok())
                .is_some_and(|m| m.is_dir());
            if is_dir_target {
                self.root
                    .symlink_dir(target, link_path)
                    .map_err(io_error_to_fs_error)
            } else {
                self.root
                    .symlink_file(target, link_path)
                    .map_err(io_error_to_fs_error)
            }
        }
    }

    fn link(&self, old_path: &str, new_path: &str, follow_symlinks: bool) -> Result<(), FsError> {
        check_host_path(old_path)?;
        check_host_path(new_path)?;
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if old_path.is_empty() || new_path.is_empty() {
            return Err(FsError::errno(Errno::Perm));
        }
        let source = if follow_symlinks {
            self.resolve_symlink_within_root(old_path)?
        } else {
            old_path.to_string()
        };
        self.root
            .hard_link(&source, &self.root, new_path)
            .map_err(io_error_to_fs_error)
    }
}

/// On Windows, refuse a path the folder would read as a device, a drive, or a stream, or as a
/// name with its last dots and spaces trimmed, as a mount the caller serves does. Elsewhere
/// these are ordinary names of the host's files.
fn check_host_path(path: &str) -> Result<(), FsError> {
    #[cfg(windows)]
    crate::path::check_host_name_parts(path).map_err(FsError::errno)?;
    let _ = path;
    Ok(())
}

fn join_relative_within_root(base_path: &str, target: &str) -> Result<String, FsError> {
    let mut parts: Vec<&str> = base_path.split('/').filter(|s| !s.is_empty()).collect();
    parts.pop();
    for seg in target.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            if parts.pop().is_none() {
                return Err(FsError::errno(Errno::Perm));
            }
            continue;
        }
        parts.push(seg);
    }
    Ok(parts.join("/"))
}

#[cfg(windows)]
fn set_windows_dir_times(root: &Dir, path: &str, times: FileTimes) -> Result<(), FsError> {
    let mut opts = OpenOptions::new();
    opts.access_mode(WIN_FILE_WRITE_ATTRIBUTES);
    opts.custom_flags(WIN_FILE_FLAG_BACKUP_SEMANTICS);
    let target = if path.is_empty() { "." } else { path };
    let cap_file = root
        .open_with(target, &opts)
        .map_err(io_error_to_fs_error)?;
    let std_file = cap_file.into_std();
    std_file.set_times(times).map_err(io_error_to_fs_error)
}

fn io_error_to_fs_error(err: std::io::Error) -> FsError {
    #[cfg(unix)]
    if let Some(raw) = err.raw_os_error() {
        let errno = match raw {
            libc::ENXIO => Some(Errno::Nxio),
            libc::ELOOP => Some(Errno::Loop),
            libc::ENOTDIR => Some(Errno::NotDir),
            libc::EISDIR => Some(Errno::IsDir),
            libc::ENOTEMPTY => Some(Errno::NotEmpty),
            libc::EXDEV => Some(Errno::Xdev),
            libc::EROFS => Some(Errno::Rofs),
            libc::ENAMETOOLONG => Some(Errno::NameTooLong),
            libc::EEXIST => Some(Errno::Exist),
            libc::ENOENT => Some(Errno::NoEnt),
            libc::EACCES => Some(Errno::Acces),
            libc::EPERM => Some(Errno::Perm),
            libc::ENOSPC => Some(Errno::NoSpc),
            libc::EFBIG => Some(Errno::Fbig),
            libc::EMFILE => Some(Errno::Mfile),
            libc::EBUSY => Some(Errno::Busy),
            libc::EINVAL => Some(Errno::Inval),
            _ => None,
        };
        if let Some(code) = errno {
            return FsError::errno(code);
        }
    }
    FsError::errno(Errno::from_io_error(&err))
}

/// Set whether each write to `file` goes to its end, wherever that is as the write is made. On
/// Windows no such setting is kept, and [`append_all`] asks for it at each write.
fn set_appends(file: &StdFile, append: bool) -> Result<(), FsError> {
    #[cfg(unix)]
    {
        use rustix::fs::{OFlags, fcntl_getfl, fcntl_setfl};
        let set = |e: rustix::io::Errno| io_error_to_fs_error(e.into());
        let mut flags = fcntl_getfl(file).map_err(set)?;
        flags.set(OFlags::APPEND, append);
        fcntl_setfl(file, flags).map_err(set)?;
    }
    #[cfg(not(unix))]
    let _ = (file, append);
    Ok(())
}

/// Write `data` at the end of `file`, as one step with finding the end, so what another process
/// or another run appends at the same time is kept.
fn append_all(file: &mut StdFile, mut data: &[u8]) -> std::io::Result<()> {
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileExt;
        // Windows reads this offset as the end of the file at the moment of the write.
        const AT_THE_END: u64 = u64::MAX;
        while !data.is_empty() {
            match file.seek_write(data, AT_THE_END) {
                Ok(0) => return Err(ErrorKind::WriteZero.into()),
                Ok(n) => data = &data[n..],
                Err(e) if e.kind() == ErrorKind::Interrupted => {}
                Err(e) => return Err(e),
            }
        }
        Ok(())
    }
    #[cfg(not(windows))]
    {
        file.seek(SeekFrom::End(0))?;
        file.write_all(std::mem::take(&mut data))
    }
}

fn std_file_to_stat(file: &StdFile, meta: &std::fs::Metadata) -> Result<FileStat, FsError> {
    #[cfg(windows)]
    {
        if let Ok(cap_meta) = Metadata::from_file(file) {
            return Ok(cap_metadata_to_stat(&cap_meta));
        }
    }
    let _ = file;
    Ok(std_metadata_to_stat(meta))
}

fn std_metadata_to_stat(meta: &std::fs::Metadata) -> FileStat {
    let file_type = std_file_type_to_wasi(&meta.file_type());
    let atim_ns = system_time_to_ns(meta.accessed().ok());
    let mtim_ns = system_time_to_ns(meta.modified().ok());
    #[cfg(unix)]
    let (dev, ino, nlink, ctim_ns) = {
        use std::os::unix::fs::MetadataExt;
        let ctim_ns = unix_time_to_ns(meta.ctime(), meta.ctime_nsec());
        (meta.dev(), meta.ino(), meta.nlink(), ctim_ns)
    };
    #[cfg(not(unix))]
    let (dev, ino, nlink, ctim_ns) = (1, 1, 1, mtim_ns);
    FileStat {
        dev,
        ino,
        file_type,
        nlink,
        size: meta.len(),
        atim_ns,
        mtim_ns,
        ctim_ns,
    }
}

fn cap_metadata_to_stat(meta: &Metadata) -> FileStat {
    let file_type = cap_file_type_to_wasi(&meta.file_type());
    let ns = |t: std::io::Result<cap_std::time::SystemTime>| {
        t.ok().map(|t| system_time_to_ns(Some(t.into_std())))
    };
    let atim_ns = ns(meta.accessed()).unwrap_or(0);
    let mtim_ns = ns(meta.modified()).unwrap_or(0);
    #[cfg(unix)]
    let (dev, ino, nlink, ctim_ns) = {
        use cap_std::fs::MetadataExt;
        let ctim_ns = unix_time_to_ns(meta.ctime(), meta.ctime_nsec());
        (meta.dev(), meta.ino(), meta.nlink(), ctim_ns)
    };
    // The time a file last changed in any way is not to be had here, so the time its bytes did
    // stands for it.
    #[cfg(windows)]
    let (dev, ino, nlink, ctim_ns) = (
        u64::from(_WindowsByHandle::volume_serial_number(meta).unwrap_or(1)),
        _WindowsByHandle::file_index(meta).unwrap_or(1),
        u64::from(_WindowsByHandle::number_of_links(meta).unwrap_or(1)),
        mtim_ns,
    );
    FileStat {
        dev,
        ino,
        file_type,
        nlink,
        size: meta.len(),
        atim_ns,
        mtim_ns,
        ctim_ns,
    }
}

fn cap_metadata_ino(meta: &Metadata, fallback_name: &str) -> u64 {
    #[cfg(unix)]
    {
        let _ = fallback_name;
        use cap_std::fs::MetadataExt;
        meta.ino()
    }
    #[cfg(windows)]
    {
        _WindowsByHandle::file_index(meta).unwrap_or_else(|| fallback_ino(fallback_name))
    }
}

fn std_file_type_to_wasi(ft: &std::fs::FileType) -> FileType {
    if ft.is_file() {
        FileType::RegularFile
    } else if ft.is_dir() {
        FileType::Directory
    } else if ft.is_symlink() {
        FileType::SymbolicLink
    } else {
        #[cfg(unix)]
        {
            use std::os::unix::fs::FileTypeExt;
            if ft.is_block_device() {
                return FileType::BlockDevice;
            }
            if ft.is_char_device() {
                return FileType::CharacterDevice;
            }
            if ft.is_socket() {
                return FileType::SocketStream;
            }
        }
        FileType::Unknown
    }
}

fn cap_file_type_to_wasi(ft: &cap_std::fs::FileType) -> FileType {
    if ft.is_file() {
        FileType::RegularFile
    } else if ft.is_dir() {
        FileType::Directory
    } else if ft.is_symlink() {
        FileType::SymbolicLink
    } else {
        FileType::Unknown
    }
}

#[cfg(unix)]
fn unix_time_to_ns(seconds: i64, nanos: i64) -> u64 {
    let nanos = i128::from(seconds) * 1_000_000_000 + i128::from(nanos);
    u64::try_from(nanos.max(0)).unwrap_or(u64::MAX)
}

fn system_time_to_ns(t: Option<SystemTime>) -> u64 {
    t.and_then(|st| st.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos().min(u128::from(u64::MAX)) as u64)
        .unwrap_or(0)
}

fn fallback_ino(name: &str) -> u64 {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in name.bytes() {
        h ^= u64::from(b);
        h = h.wrapping_mul(0x100000001b3);
    }
    if h == 0 { 1 } else { h }
}

#[cfg(test)]
mod tests {
    use super::HiddenNames;

    #[test]
    fn a_short_name_windows_could_give_a_hidden_folder_is_known() {
        let hidden = HiddenNames("wasiverse-root-".to_string());
        for name in ["wasive~1", "wasive~12", "wa3f0b~1", "wa00ff~2"] {
            assert!(hidden.is_short_name(name), "{name}");
        }
        for name in [
            "wasive", "wasive~", "wasive~x", "wasiv~1", "wa3g0b~1", "wé3f0~1", "docume~1", "~1",
        ] {
            assert!(!hidden.is_short_name(name), "{name}");
        }
        assert!(hidden.hides("Wasiverse-Root-1-2-0"));
        assert!(!hidden.hides("wasiverse-rooms"));
    }
}
