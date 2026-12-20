#![forbid(unsafe_code)]
//! In-memory handle-based filesystem with byte staging budgets and direct read-only host file backing.

use crate::fs::{
    AccessMode, FdFlags, FsError, FsHandle, HandleFs, OpenFlags, OpenedHandle, StagedByteBudget,
    TimeSpec, WriteTarget, grow_staged_vec, shrink_staged_vec,
};
use crate::types::{DirEntry, DirPage, Errno, FileStat, FileType};
use std::collections::{BTreeMap, VecDeque};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::ops::Bound;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

const ROOT_INO: u64 = 1;
const MAX_SYMLINK_DEPTH: usize = 40;

struct HostFileBacking {
    file: Mutex<File>,
    size: u64,
}

enum NodeKind {
    Dir(BTreeMap<String, u64>),
    MemoryFile(Vec<u8>),
    ReadOnlyHostFile(Arc<HostFileBacking>),
    Symlink(String),
}

struct Inode {
    id: u64,
    parent: Option<u64>,
    kind: NodeKind,
    nlink: u64,
    open_handles: usize,
    atim_ns: u64,
    mtim_ns: u64,
    ctim_ns: u64,
}

impl Inode {
    fn file_type(&self) -> FileType {
        match &self.kind {
            NodeKind::Dir(_) => FileType::Directory,
            NodeKind::MemoryFile(_) | NodeKind::ReadOnlyHostFile(_) => FileType::RegularFile,
            NodeKind::Symlink(_) => FileType::SymbolicLink,
        }
    }

    fn size(&self) -> u64 {
        match &self.kind {
            NodeKind::Dir(_) => 0,
            NodeKind::MemoryFile(buf) => buf.len() as u64,
            NodeKind::ReadOnlyHostFile(backing) => backing.size,
            NodeKind::Symlink(target) => target.len() as u64,
        }
    }

    fn to_stat(&self) -> FileStat {
        FileStat {
            dev: 1,
            ino: self.id,
            file_type: self.file_type(),
            nlink: self.nlink,
            size: self.size(),
            atim_ns: self.atim_ns,
            mtim_ns: self.mtim_ns,
            ctim_ns: self.ctim_ns,
        }
    }
}

struct OpenMemHandle {
    inode: u64,
    writable: bool,
    append: bool,
}

struct MemFsInner {
    next_ino: u64,
    next_handle: FsHandle,
    budget: StagedByteBudget,
    inodes: BTreeMap<u64, Inode>,
    handles: BTreeMap<FsHandle, OpenMemHandle>,
}

impl Drop for MemFsInner {
    fn drop(&mut self) {
        for (_, node) in std::mem::take(&mut self.inodes) {
            if let NodeKind::MemoryFile(buf) = node.kind {
                self.budget.release(buf.capacity());
            }
        }
    }
}

impl MemFsInner {
    fn new(budget: StagedByteBudget) -> Self {
        let now = now_ns();
        let mut inodes = BTreeMap::new();
        inodes.insert(
            ROOT_INO,
            Inode {
                id: ROOT_INO,
                parent: None,
                kind: NodeKind::Dir(BTreeMap::new()),
                nlink: 1,
                open_handles: 0,
                atim_ns: now,
                mtim_ns: now,
                ctim_ns: now,
            },
        );
        Self {
            next_ino: ROOT_INO + 1,
            next_handle: 1,
            budget,
            inodes,
            handles: BTreeMap::new(),
        }
    }

    fn alloc_inode(&mut self, kind: NodeKind, mtim_ns: u64) -> u64 {
        self.alloc_inode_with_parent(kind, None, mtim_ns)
    }

    fn alloc_inode_with_parent(
        &mut self,
        kind: NodeKind,
        parent: Option<u64>,
        mtim_ns: u64,
    ) -> u64 {
        let id = self.next_ino;
        self.next_ino += 1;
        self.inodes.insert(
            id,
            Inode {
                id,
                parent,
                kind,
                nlink: 1,
                open_handles: 0,
                atim_ns: mtim_ns,
                mtim_ns,
                ctim_ns: mtim_ns,
            },
        );
        id
    }

    fn release_link(&mut self, ino: u64) {
        let should_gc = if let Some(node) = self.inodes.get_mut(&ino) {
            node.nlink = node.nlink.saturating_sub(1);
            node.nlink == 0 && node.open_handles == 0
        } else {
            false
        };
        if should_gc
            && let Some(removed) = self.inodes.remove(&ino)
            && let NodeKind::MemoryFile(buf) = removed.kind
        {
            self.budget.release(buf.capacity());
        }
    }

    fn release_handle_ref(&mut self, ino: u64) {
        let should_gc = if let Some(node) = self.inodes.get_mut(&ino) {
            node.open_handles = node.open_handles.saturating_sub(1);
            node.nlink == 0 && node.open_handles == 0
        } else {
            false
        };
        if should_gc
            && let Some(removed) = self.inodes.remove(&ino)
            && let NodeKind::MemoryFile(buf) = removed.kind
        {
            self.budget.release(buf.capacity());
        }
    }

    fn ensure_dir_chain(&mut self, segments: &[&str]) -> u64 {
        let mut cur = ROOT_INO;
        let now = now_ns();
        for seg in segments {
            let existing = match self.inodes.get(&cur) {
                Some(Inode {
                    kind: NodeKind::Dir(children),
                    ..
                }) => children.get(*seg).copied(),
                _ => None,
            };
            if let Some(child_ino) = existing {
                if matches!(
                    self.inodes.get(&child_ino).map(|n| &n.kind),
                    Some(NodeKind::Dir(_))
                ) {
                    cur = child_ino;
                    continue;
                }
                self.release_link(child_ino);
            }
            let dir_ino =
                self.alloc_inode_with_parent(NodeKind::Dir(BTreeMap::new()), Some(cur), now);
            if let Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) = self.inodes.get_mut(&cur)
            {
                children.insert((*seg).to_string(), dir_ino);
            }
            cur = dir_ino;
        }
        cur
    }

    fn resolve_inode(&self, path: &str, follow_final: bool) -> Result<u64, Errno> {
        if path.is_empty() {
            return Ok(ROOT_INO);
        }
        let mut queue: VecDeque<String> = path
            .split('/')
            .filter(|s| !s.is_empty())
            .map(ToString::to_string)
            .collect();
        let mut stack: Vec<u64> = vec![ROOT_INO];
        let mut symlinks_followed = 0usize;

        while let Some(seg) = queue.pop_front() {
            if seg.is_empty() || seg == "." {
                continue;
            }
            if seg == ".." {
                if stack.len() <= 1 {
                    return Err(Errno::Perm);
                }
                stack.pop();
                continue;
            }
            let cur = *stack.last().unwrap();
            let child_ino = match self.inodes.get(&cur) {
                Some(Inode {
                    kind: NodeKind::Dir(children),
                    ..
                }) => children.get(&seg).copied().ok_or(Errno::NoEnt)?,
                Some(_) => return Err(Errno::NotDir),
                None => return Err(Errno::NoEnt),
            };
            let is_last = queue.is_empty();
            match self.inodes.get(&child_ino) {
                Some(Inode {
                    kind: NodeKind::Symlink(target),
                    ..
                }) => {
                    if is_last && !follow_final {
                        return Ok(child_ino);
                    }
                    symlinks_followed += 1;
                    if symlinks_followed > MAX_SYMLINK_DEPTH {
                        return Err(Errno::Loop);
                    }
                    if target.starts_with('/') {
                        return Err(Errno::Perm);
                    }
                    push_target_front(&mut queue, target);
                }
                Some(Inode {
                    kind: NodeKind::Dir(_),
                    ..
                }) => {
                    stack.push(child_ino);
                }
                Some(_) => {
                    if !is_last {
                        return Err(Errno::NotDir);
                    }
                    return Ok(child_ino);
                }
                None => return Err(Errno::NoEnt),
            }
        }
        Ok(*stack.last().unwrap())
    }

    fn resolve_parent_and_leaf(&self, path: &str) -> Result<(u64, String), Errno> {
        if path.is_empty() {
            return Err(Errno::Inval);
        }
        let mut parts: Vec<&str> = path.split('/').filter(|s| !s.is_empty()).collect();
        let leaf = parts.pop().ok_or(Errno::Inval)?.to_string();
        if leaf == "." || leaf == ".." {
            return Err(Errno::Inval);
        }
        let parent_path = parts.join("/");
        let parent_ino = self.resolve_inode(&parent_path, true)?;
        match self.inodes.get(&parent_ino) {
            Some(Inode {
                kind: NodeKind::Dir(_),
                ..
            }) => Ok((parent_ino, leaf)),
            Some(_) => Err(Errno::NotDir),
            None => Err(Errno::NoEnt),
        }
    }

    fn resolve_for_open(
        &mut self,
        path: &str,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
    ) -> Result<(u64, bool), Errno> {
        if path.is_empty() {
            if open_flags.create && open_flags.exclusive {
                return Err(Errno::Exist);
            }
            return Ok((ROOT_INO, false));
        }

        let mut queue: VecDeque<String> = path
            .split('/')
            .filter(|s| !s.is_empty())
            .map(ToString::to_string)
            .collect();
        let mut stack: Vec<u64> = vec![ROOT_INO];
        let mut symlinks_followed = 0usize;

        while let Some(seg) = queue.pop_front() {
            if seg.is_empty() || seg == "." {
                continue;
            }
            if seg == ".." {
                if stack.len() <= 1 {
                    return Err(Errno::Perm);
                }
                stack.pop();
                continue;
            }
            let cur = *stack.last().unwrap();
            let lookup = match self.inodes.get(&cur) {
                Some(Inode {
                    kind: NodeKind::Dir(children),
                    ..
                }) => children.get(&seg).copied(),
                Some(_) => return Err(Errno::NotDir),
                None => return Err(Errno::NoEnt),
            };
            let is_last = queue.is_empty();
            match lookup {
                None => {
                    if !is_last || !open_flags.create {
                        return Err(Errno::NoEnt);
                    }
                    if folder_only {
                        return Err(Errno::NoEnt);
                    }
                    let now = now_ns();
                    let new_ino = self.alloc_inode(NodeKind::MemoryFile(Vec::new()), now);
                    if let Some(Inode {
                        kind: NodeKind::Dir(children),
                        mtim_ns,
                        ctim_ns,
                        ..
                    }) = self.inodes.get_mut(&cur)
                    {
                        children.insert(seg, new_ino);
                        *mtim_ns = now;
                        *ctim_ns = now;
                    }
                    return Ok((new_ino, true));
                }
                Some(child_ino) => {
                    if is_last && open_flags.create && open_flags.exclusive {
                        return Err(Errno::Exist);
                    }
                    let symlink_target = match self.inodes.get(&child_ino) {
                        Some(Inode {
                            kind: NodeKind::Symlink(target),
                            ..
                        }) => Some(target.clone()),
                        Some(Inode {
                            kind: NodeKind::Dir(_),
                            ..
                        }) => {
                            stack.push(child_ino);
                            continue;
                        }
                        Some(_) => {
                            if !is_last {
                                return Err(Errno::NotDir);
                            }
                            return Ok((child_ino, false));
                        }
                        None => return Err(Errno::NoEnt),
                    };
                    if let Some(target) = symlink_target {
                        if is_last && !follow_symlinks {
                            return Err(Errno::Loop);
                        }
                        symlinks_followed += 1;
                        if symlinks_followed > MAX_SYMLINK_DEPTH {
                            return Err(Errno::Loop);
                        }
                        if target.starts_with('/') {
                            return Err(Errno::Perm);
                        }
                        push_target_front(&mut queue, &target);
                    }
                }
            }
        }
        Ok((*stack.last().unwrap(), false))
    }

    fn is_ancestor_of(&self, ancestor_ino: u64, mut candidate_ino: u64) -> bool {
        let mut steps = 0usize;
        let max_steps = self.inodes.len();
        loop {
            if candidate_ino == ancestor_ino {
                return true;
            }
            if steps >= max_steps {
                return false;
            }
            steps += 1;
            match self.inodes.get(&candidate_ino).and_then(|n| n.parent) {
                Some(parent) => candidate_ino = parent,
                None => return false,
            }
        }
    }
}

/// In-memory virtual filesystem supporting directories, regular files, symlinks, hard links,
/// staging byte limits, and zero-copy read-only host file backing.
pub struct MemFs {
    writable: bool,
    inner: Mutex<MemFsInner>,
}

impl MemFs {
    pub fn new(writable: bool, max_staged_bytes: usize) -> Self {
        Self::with_budget(writable, StagedByteBudget::new(max_staged_bytes))
    }

    pub fn with_budget(writable: bool, budget: StagedByteBudget) -> Self {
        Self {
            writable,
            inner: Mutex::new(MemFsInner::new(budget)),
        }
    }

    /// Create a directory and any missing parent directories.
    pub fn add_dir(&self, path: &str) {
        let segs = clean_segments(path);
        let mut guard = self.inner.lock().unwrap();
        guard.ensure_dir_chain(&segs);
    }

    /// Insert or replace an in-memory regular file and create any missing parent directories.
    pub fn add_file_bytes(&self, path: &str, mut data: Vec<u8>) {
        let segs = clean_segments(path);
        let Some((leaf, parent_segs)) = segs.split_last() else {
            return;
        };
        data.shrink_to_fit();
        let data_cap = data.capacity();
        let mut guard = self.inner.lock().unwrap();
        let parent_ino = guard.ensure_dir_chain(parent_segs);
        let existing = match guard.inodes.get(&parent_ino) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children.get(*leaf).copied(),
            _ => None,
        };
        if let Some(old_ino) = existing {
            guard.release_link(old_ino);
        }
        let now = now_ns();
        let file_ino = guard.alloc_inode(NodeKind::MemoryFile(data), now);
        guard.budget.force_add(data_cap);
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            ..
        }) = guard.inodes.get_mut(&parent_ino)
        {
            children.insert((*leaf).to_string(), file_ino);
        }
    }

    /// Mount a read-only host file directly into the tree without loading its contents into RAM.
    pub fn add_readonly_host_file(&self, path: &str, host_path: PathBuf) -> std::io::Result<()> {
        let file = crate::open_readonly_host_file(&host_path)?;
        self.add_readonly_host_handle(path, file)
    }

    /// Mount a host file already open, read-only, as [`MemFs::add_readonly_host_file`] does. It
    /// is read through this handle alone, so it stays the file that was opened.
    #[doc(hidden)]
    pub fn add_readonly_host_handle(&self, path: &str, file: File) -> std::io::Result<()> {
        let meta = file.metadata()?;
        let size = meta.len();
        let mtim_ns = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos().min(u128::from(u64::MAX)) as u64)
            .unwrap_or(0);
        let backing = Arc::new(HostFileBacking {
            file: Mutex::new(file),
            size,
        });

        let segs = clean_segments(path);
        let Some((leaf, parent_segs)) = segs.split_last() else {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "host file path must not be empty",
            ));
        };
        let mut guard = self.inner.lock().unwrap();
        let parent_ino = guard.ensure_dir_chain(parent_segs);
        let existing = match guard.inodes.get(&parent_ino) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children.get(*leaf).copied(),
            _ => None,
        };
        if let Some(old_ino) = existing {
            guard.release_link(old_ino);
        }
        let file_ino = guard.alloc_inode(NodeKind::ReadOnlyHostFile(backing), mtim_ns);
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            ..
        }) = guard.inodes.get_mut(&parent_ino)
        {
            children.insert((*leaf).to_string(), file_ino);
        }
        Ok(())
    }

    pub fn into_arc(self) -> Arc<dyn HandleFs> {
        Arc::new(self)
    }
}

impl HandleFs for MemFs {
    fn open(
        &self,
        path: &str,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Result<OpenedHandle, FsError> {
        let needs_write =
            access.allows_write() || open_flags.create || open_flags.truncate || fd_flags.append;
        if needs_write && !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }

        let mut guard = self.inner.lock().unwrap();
        let (ino, _created) =
            guard.resolve_for_open(path, folder_only, follow_symlinks, open_flags)?;

        let handle_writable = {
            let node = guard.inodes.get(&ino).ok_or(Errno::NoEnt)?;
            match &node.kind {
                NodeKind::Dir(_) => {
                    if access.allows_write() || open_flags.truncate || fd_flags.append {
                        return Err(FsError::errno(Errno::IsDir));
                    }
                    false
                }
                NodeKind::ReadOnlyHostFile(_) => {
                    if folder_only {
                        return Err(FsError::errno(Errno::NotDir));
                    }
                    if access.allows_write() || open_flags.truncate || fd_flags.append {
                        return Err(FsError::errno(Errno::Perm));
                    }
                    false
                }
                NodeKind::MemoryFile(_) => {
                    if folder_only {
                        return Err(FsError::errno(Errno::NotDir));
                    }
                    access.allows_write() || fd_flags.append
                }
                NodeKind::Symlink(_) => return Err(FsError::errno(Errno::Loop)),
            }
        };

        if open_flags.truncate {
            let budget = guard.budget.clone();
            if let Some(Inode {
                kind: NodeKind::MemoryFile(buf),
                mtim_ns,
                ctim_ns,
                ..
            }) = guard.inodes.get_mut(&ino)
            {
                shrink_staged_vec(buf, 0, &budget);
                let now = now_ns();
                *mtim_ns = now;
                *ctim_ns = now;
            }
        }

        let stat = {
            let node = guard.inodes.get_mut(&ino).ok_or(Errno::NoEnt)?;
            node.open_handles += 1;
            node.to_stat()
        };

        let handle = guard.next_handle;
        guard.next_handle += 1;
        guard.handles.insert(
            handle,
            OpenMemHandle {
                inode: ino,
                writable: handle_writable,
                append: fd_flags.append,
            },
        );
        Ok(OpenedHandle { handle, stat })
    }

    fn read_at(&self, handle: FsHandle, offset: u64, max_bytes: usize) -> Result<Vec<u8>, FsError> {
        let host_backing = {
            let guard = self.inner.lock().unwrap();
            let open = guard.handles.get(&handle).ok_or(Errno::Badf)?;
            let node = guard.inodes.get(&open.inode).ok_or(Errno::Badf)?;
            match &node.kind {
                NodeKind::Dir(_) => return Err(FsError::errno(Errno::IsDir)),
                NodeKind::Symlink(_) => return Err(FsError::errno(Errno::Badf)),
                NodeKind::MemoryFile(buf) => {
                    let Ok(off) = usize::try_from(offset) else {
                        return Ok(Vec::new());
                    };
                    if off >= buf.len() || max_bytes == 0 {
                        return Ok(Vec::new());
                    }
                    let end = off.saturating_add(max_bytes).min(buf.len());
                    return Ok(buf[off..end].to_vec());
                }
                NodeKind::ReadOnlyHostFile(backing) => Arc::clone(backing),
            }
        };

        if offset >= host_backing.size || max_bytes == 0 {
            return Ok(Vec::new());
        }
        let remaining = (host_backing.size - offset) as usize;
        let to_read = max_bytes.min(remaining);
        let mut out = vec![0u8; to_read];
        let mut file = host_backing.file.lock().unwrap();
        file.seek(SeekFrom::Start(offset))
            .map_err(|e| FsError::errno(Errno::from_io_error(&e)))?;
        let mut filled = 0usize;
        while filled < to_read {
            match file.read(&mut out[filled..]) {
                Ok(0) => break,
                Ok(n) => filled += n,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(FsError::errno(Errno::from_io_error(&e))),
            }
        }
        out.truncate(filled);
        Ok(out)
    }

    fn write(&self, handle: FsHandle, target: WriteTarget, data: &[u8]) -> Result<u64, FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        let mut guard = self.inner.lock().unwrap();
        let (ino, append) = {
            let open = guard.handles.get(&handle).ok_or(Errno::Badf)?;
            if !open.writable {
                return Err(FsError::errno(Errno::Badf));
            }
            (open.inode, open.append)
        };

        let budget = guard.budget.clone();
        let now = now_ns();
        let node = guard.inodes.get_mut(&ino).ok_or(Errno::Badf)?;
        match &mut node.kind {
            NodeKind::Dir(_) => return Err(FsError::errno(Errno::IsDir)),
            NodeKind::ReadOnlyHostFile(_) => return Err(FsError::errno(Errno::Perm)),
            NodeKind::Symlink(_) => return Err(FsError::errno(Errno::Badf)),
            NodeKind::MemoryFile(buf) => {
                let start = match target {
                    WriteTarget::Append => buf.len(),
                    WriteTarget::At(_) if append => buf.len(),
                    WriteTarget::At(off) => usize::try_from(off).map_err(|_| Errno::Fbig)?,
                };
                let end = start.checked_add(data.len()).ok_or(Errno::Fbig)?;
                let new_len = end.max(buf.len());
                if new_len > buf.len() {
                    grow_staged_vec(buf, new_len, &budget)?;
                }
                buf[start..start + data.len()].copy_from_slice(data);
                node.mtim_ns = now;
                node.ctim_ns = now;
            }
        }
        Ok(data.len() as u64)
    }

    fn set_size(&self, handle: FsHandle, size: u64) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        let new_len = usize::try_from(size).map_err(|_| Errno::Fbig)?;
        let mut guard = self.inner.lock().unwrap();
        let ino = {
            let open = guard.handles.get(&handle).ok_or(Errno::Badf)?;
            if !open.writable {
                return Err(FsError::errno(Errno::Badf));
            }
            open.inode
        };
        let budget = guard.budget.clone();
        let now = now_ns();
        let node = guard.inodes.get_mut(&ino).ok_or(Errno::Badf)?;
        match &mut node.kind {
            NodeKind::MemoryFile(buf) => {
                if new_len > buf.len() {
                    grow_staged_vec(buf, new_len, &budget)?;
                } else if new_len < buf.len() {
                    shrink_staged_vec(buf, new_len, &budget);
                }
                node.mtim_ns = now;
                node.ctim_ns = now;
                Ok(())
            }
            NodeKind::Dir(_) => Err(FsError::errno(Errno::IsDir)),
            NodeKind::ReadOnlyHostFile(_) => Err(FsError::errno(Errno::Perm)),
            NodeKind::Symlink(_) => Err(FsError::errno(Errno::Badf)),
        }
    }

    fn set_flags(&self, handle: FsHandle, fd_flags: FdFlags) -> Result<(), FsError> {
        let mut guard = self.inner.lock().unwrap();
        let open = guard.handles.get_mut(&handle).ok_or(Errno::Badf)?;
        open.append = fd_flags.append;
        Ok(())
    }

    fn stat_handle(&self, handle: FsHandle) -> Result<FileStat, FsError> {
        let guard = self.inner.lock().unwrap();
        let open = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        let node = guard.inodes.get(&open.inode).ok_or(Errno::Badf)?;
        Ok(node.to_stat())
    }

    fn sync(&self, handle: FsHandle, _data_only: bool) -> Result<(), FsError> {
        let guard = self.inner.lock().unwrap();
        let _ = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        Ok(())
    }

    fn close(&self, handle: FsHandle, _commit: bool) -> Result<(), FsError> {
        let mut guard = self.inner.lock().unwrap();
        let open = guard.handles.remove(&handle).ok_or(Errno::Badf)?;
        guard.release_handle_ref(open.inode);
        Ok(())
    }

    fn readdir_page(
        &self,
        handle: FsHandle,
        cursor: Option<&str>,
        max_entries: usize,
    ) -> Result<DirPage, FsError> {
        let guard = self.inner.lock().unwrap();
        let open = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        let children = match guard.inodes.get(&open.inode) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children,
            Some(_) => return Err(FsError::errno(Errno::NotDir)),
            None => return Err(FsError::errno(Errno::Badf)),
        };

        let take = max_entries.max(1);
        let mut iter: Box<dyn Iterator<Item = (&String, &u64)> + '_> = match cursor {
            None => Box::new(children.iter()),
            Some(c) => Box::new(children.range::<str, _>((Bound::Excluded(c), Bound::Unbounded))),
        };

        let mut entries = Vec::with_capacity(take.min(children.len()));
        for (name, &child_ino) in iter.by_ref().take(take) {
            if let Some(child) = guard.inodes.get(&child_ino) {
                entries.push(DirEntry {
                    name: name.clone(),
                    file_type: child.file_type(),
                    ino: child.id,
                });
            }
        }
        let next_cursor = if iter.next().is_some() {
            entries.last().map(|e| e.name.clone())
        } else {
            None
        };
        Ok(DirPage {
            entries,
            next_cursor,
        })
    }

    fn stat_path(&self, path: &str, follow_symlinks: bool) -> Result<FileStat, FsError> {
        let guard = self.inner.lock().unwrap();
        let ino = guard.resolve_inode(path, follow_symlinks)?;
        let node = guard.inodes.get(&ino).ok_or(Errno::NoEnt)?;
        Ok(node.to_stat())
    }

    fn mkdir(&self, path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if path.is_empty() {
            return Err(FsError::errno(Errno::Exist));
        }
        let mut guard = self.inner.lock().unwrap();
        let (parent_ino, leaf) = guard.resolve_parent_and_leaf(path)?;
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            ..
        }) = guard.inodes.get(&parent_ino)
            && children.contains_key(&leaf)
        {
            return Err(FsError::errno(Errno::Exist));
        }
        let now = now_ns();
        let dir_ino =
            guard.alloc_inode_with_parent(NodeKind::Dir(BTreeMap::new()), Some(parent_ino), now);
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            mtim_ns,
            ctim_ns,
            ..
        }) = guard.inodes.get_mut(&parent_ino)
        {
            children.insert(leaf, dir_ino);
            *mtim_ns = now;
            *ctim_ns = now;
        }
        Ok(())
    }

    fn unlink(&self, path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if path.is_empty() {
            return Err(FsError::errno(Errno::IsDir));
        }
        let mut guard = self.inner.lock().unwrap();
        let (parent_ino, leaf) = guard.resolve_parent_and_leaf(path)?;
        let target_ino = match guard.inodes.get(&parent_ino) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children.get(&leaf).copied().ok_or(Errno::NoEnt)?,
            _ => return Err(FsError::errno(Errno::NotDir)),
        };
        if matches!(
            guard.inodes.get(&target_ino).map(|n| &n.kind),
            Some(NodeKind::Dir(_))
        ) {
            return Err(FsError::errno(Errno::IsDir));
        }
        let now = now_ns();
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            mtim_ns,
            ctim_ns,
            ..
        }) = guard.inodes.get_mut(&parent_ino)
        {
            children.remove(&leaf);
            *mtim_ns = now;
            *ctim_ns = now;
        }
        guard.release_link(target_ino);
        Ok(())
    }

    fn rmdir(&self, path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if path.is_empty() {
            return Err(FsError::errno(Errno::Busy));
        }
        let mut guard = self.inner.lock().unwrap();
        let (parent_ino, leaf) = guard.resolve_parent_and_leaf(path)?;
        let target_ino = match guard.inodes.get(&parent_ino) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children.get(&leaf).copied().ok_or(Errno::NoEnt)?,
            _ => return Err(FsError::errno(Errno::NotDir)),
        };
        match guard.inodes.get(&target_ino) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => {
                if !children.is_empty() {
                    return Err(FsError::errno(Errno::NotEmpty));
                }
            }
            Some(_) => return Err(FsError::errno(Errno::NotDir)),
            None => return Err(FsError::errno(Errno::NoEnt)),
        }
        let now = now_ns();
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            mtim_ns,
            ctim_ns,
            ..
        }) = guard.inodes.get_mut(&parent_ino)
        {
            children.remove(&leaf);
            *mtim_ns = now;
            *ctim_ns = now;
        }
        guard.release_link(target_ino);
        Ok(())
    }

    fn rename(&self, old_path: &str, new_path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if old_path.is_empty() || new_path.is_empty() {
            return Err(FsError::errno(Errno::Busy));
        }
        let mut guard = self.inner.lock().unwrap();
        let (old_parent, old_leaf) = guard.resolve_parent_and_leaf(old_path)?;
        let (new_parent, new_leaf) = guard.resolve_parent_and_leaf(new_path)?;

        let old_ino = match guard.inodes.get(&old_parent) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children.get(&old_leaf).copied().ok_or(Errno::NoEnt)?,
            _ => return Err(FsError::errno(Errno::NotDir)),
        };

        if old_parent == new_parent && old_leaf == new_leaf {
            return Ok(());
        }

        let old_is_dir = matches!(
            guard.inodes.get(&old_ino).map(|n| &n.kind),
            Some(NodeKind::Dir(_))
        );
        if old_is_dir && guard.is_ancestor_of(old_ino, new_parent) {
            return Err(FsError::errno(Errno::Inval));
        }

        let existing_new = match guard.inodes.get(&new_parent) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children.get(&new_leaf).copied(),
            _ => return Err(FsError::errno(Errno::NotDir)),
        };

        if let Some(target_ino) = existing_new {
            if target_ino == old_ino {
                return Ok(());
            }
            match guard.inodes.get(&target_ino) {
                Some(Inode {
                    kind: NodeKind::Dir(children),
                    ..
                }) => {
                    if !old_is_dir {
                        return Err(FsError::errno(Errno::IsDir));
                    }
                    if !children.is_empty() {
                        return Err(FsError::errno(Errno::NotEmpty));
                    }
                }
                Some(_) if old_is_dir => {
                    return Err(FsError::errno(Errno::NotDir));
                }
                _ => {}
            }
        }

        let now = now_ns();
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            mtim_ns,
            ctim_ns,
            ..
        }) = guard.inodes.get_mut(&old_parent)
        {
            children.remove(&old_leaf);
            *mtim_ns = now;
            *ctim_ns = now;
        }
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            mtim_ns,
            ctim_ns,
            ..
        }) = guard.inodes.get_mut(&new_parent)
        {
            children.insert(new_leaf, old_ino);
            *mtim_ns = now;
            *ctim_ns = now;
        }
        if old_is_dir && let Some(moved) = guard.inodes.get_mut(&old_ino) {
            moved.parent = Some(new_parent);
            moved.ctim_ns = now;
        }
        if let Some(replaced_ino) = existing_new {
            guard.release_link(replaced_ino);
        }
        Ok(())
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
        let mut guard = self.inner.lock().unwrap();
        let ino = if let Some(h) = handle {
            guard.handles.get(&h).ok_or(Errno::Badf)?.inode
        } else if let Some(p) = path {
            guard.resolve_inode(p, follow_symlinks)?
        } else {
            return Err(FsError::errno(Errno::Inval));
        };
        let now = now_ns();
        let node = guard.inodes.get_mut(&ino).ok_or(Errno::NoEnt)?;
        if matches!(node.kind, NodeKind::ReadOnlyHostFile(_)) {
            return Err(FsError::errno(Errno::Perm));
        }
        match atim {
            TimeSpec::Omit => {}
            TimeSpec::Now => node.atim_ns = now,
            TimeSpec::TimestampNs(ns) => node.atim_ns = ns,
        }
        match mtim {
            TimeSpec::Omit => {}
            TimeSpec::Now => node.mtim_ns = now,
            TimeSpec::TimestampNs(ns) => node.mtim_ns = ns,
        }
        node.ctim_ns = now;
        Ok(())
    }

    fn readlink(&self, path: &str) -> Result<String, FsError> {
        let guard = self.inner.lock().unwrap();
        let ino = guard.resolve_inode(path, false)?;
        match guard.inodes.get(&ino) {
            Some(Inode {
                kind: NodeKind::Symlink(target),
                ..
            }) => Ok(target.clone()),
            Some(_) => Err(FsError::errno(Errno::Inval)),
            None => Err(FsError::errno(Errno::NoEnt)),
        }
    }

    fn symlink(&self, target: &str, link_path: &str) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        if target.starts_with('/') {
            return Err(FsError::errno(Errno::Perm));
        }
        if link_path.is_empty() {
            return Err(FsError::errno(Errno::Exist));
        }
        let mut guard = self.inner.lock().unwrap();
        let (parent_ino, leaf) = guard.resolve_parent_and_leaf(link_path)?;
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            ..
        }) = guard.inodes.get(&parent_ino)
            && children.contains_key(&leaf)
        {
            return Err(FsError::errno(Errno::Exist));
        }
        let now = now_ns();
        let link_ino = guard.alloc_inode(NodeKind::Symlink(target.to_string()), now);
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            mtim_ns,
            ctim_ns,
            ..
        }) = guard.inodes.get_mut(&parent_ino)
        {
            children.insert(leaf, link_ino);
            *mtim_ns = now;
            *ctim_ns = now;
        }
        Ok(())
    }

    fn link(&self, old_path: &str, new_path: &str, follow_symlinks: bool) -> Result<(), FsError> {
        if !self.writable {
            return Err(FsError::errno(Errno::Perm));
        }
        let mut guard = self.inner.lock().unwrap();
        let target_ino = guard.resolve_inode(old_path, follow_symlinks)?;
        if matches!(
            guard.inodes.get(&target_ino).map(|n| &n.kind),
            Some(NodeKind::Dir(_))
        ) {
            return Err(FsError::errno(Errno::Perm));
        }
        let (new_parent, new_leaf) = guard.resolve_parent_and_leaf(new_path)?;
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            ..
        }) = guard.inodes.get(&new_parent)
            && children.contains_key(&new_leaf)
        {
            return Err(FsError::errno(Errno::Exist));
        }
        let now = now_ns();
        if let Some(node) = guard.inodes.get_mut(&target_ino) {
            node.nlink += 1;
            node.ctim_ns = now;
        }
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            mtim_ns,
            ctim_ns,
            ..
        }) = guard.inodes.get_mut(&new_parent)
        {
            children.insert(new_leaf, target_ino);
            *mtim_ns = now;
            *ctim_ns = now;
        }
        Ok(())
    }
}

fn clean_segments(path: &str) -> Vec<&str> {
    path.split('/')
        .filter(|s| !s.is_empty() && *s != ".")
        .collect()
}

fn push_target_front(queue: &mut VecDeque<String>, target: &str) {
    let segs: Vec<String> = target
        .split('/')
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .collect();
    for seg in segs.into_iter().rev() {
        queue.push_front(seg);
    }
}

fn now_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos()
        .min(u128::from(u64::MAX)) as u64
}
