#![forbid(unsafe_code)]
//! In-memory handle-based filesystem with staging budgets and direct read-only host file backing.

use crate::fs::{
    AccessMode, FdFlags, FsError, FsHandle, HandleFs, OpenFlags, OpenedHandle, StagedByteBudget,
    TimeSpec, WriteTarget, grow_staged_vec, shrink_staged_vec,
};
use crate::host_file::HostFile;
use crate::types::{DirEntry, DirPage, Errno, FileStat, FileType};
use std::collections::{BTreeMap, VecDeque};
use std::fs::File;
use std::ops::Bound;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

const ROOT_INO: u64 = 1;
const MAX_SYMLINK_DEPTH: usize = 40;

enum NodeKind {
    Dir(BTreeMap<String, u64>),
    MemoryFile(Vec<u8>),
    ReadOnlyHostFile(Arc<HostFile>),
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
            NodeKind::ReadOnlyHostFile(file) => file.size(),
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

/// Where a walk down a path ended.
enum Walked {
    /// At this node: a file, a folder, or a symbolic link left unfollowed.
    Node(u64),
    /// At a name that the folder `parent` does not hold; `last` when it ends the path.
    Missing {
        parent: u64,
        name: String,
        last: bool,
    },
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
        if let Some(node) = self.inodes.get_mut(&ino) {
            node.nlink = node.nlink.saturating_sub(1);
        }
        self.collect(ino);
    }

    fn release_handle_ref(&mut self, ino: u64) {
        if let Some(node) = self.inodes.get_mut(&ino) {
            node.open_handles = node.open_handles.saturating_sub(1);
        }
        self.collect(ino);
    }

    /// Drop a node that no name and no handle holds, and give its bytes back to the budget.
    fn collect(&mut self, ino: u64) {
        let unheld = self
            .inodes
            .get(&ino)
            .is_some_and(|node| node.nlink == 0 && node.open_handles == 0);
        if unheld && let Some(removed) = self.inodes.remove(&ino) {
            match removed.kind {
                NodeKind::MemoryFile(buf) => self.budget.release(buf.capacity()),
                NodeKind::Symlink(target) => self.budget.release_text(target.len()),
                NodeKind::Dir(_) | NodeKind::ReadOnlyHostFile(_) => {}
            }
        }
    }

    /// The node `name` of the folder `dir`; `None` when `dir` is no folder or has no such name.
    fn entry(&self, dir: u64, name: &str) -> Option<u64> {
        match self.inodes.get(&dir) {
            Some(Inode {
                kind: NodeKind::Dir(children),
                ..
            }) => children.get(name).copied(),
            _ => None,
        }
    }

    fn insert_entry(&mut self, dir: u64, name: String, ino: u64) {
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            ..
        }) = self.inodes.get_mut(&dir)
        {
            children.insert(name, ino);
        }
    }

    fn remove_entry(&mut self, dir: u64, name: &str) {
        if let Some(Inode {
            kind: NodeKind::Dir(children),
            ..
        }) = self.inodes.get_mut(&dir)
        {
            children.remove(name);
        }
    }

    /// Mark the folder `dir` as changed at `now`.
    fn touch(&mut self, dir: u64, now: u64) {
        if let Some(node) = self.inodes.get_mut(&dir) {
            node.mtim_ns = now;
            node.ctim_ns = now;
        }
    }

    /// Put a new file of `kind` at `name` in the folder `parents` lead to, making the folders
    /// and replacing whatever had the name.
    fn replace_file(&mut self, parents: &[&str], name: &str, kind: NodeKind, mtim_ns: u64) {
        let parent = self.ensure_dir_chain(parents);
        if let Some(old) = self.entry(parent, name) {
            self.release_link(old);
        }
        let ino = self.alloc_inode(kind, mtim_ns);
        self.insert_entry(parent, name.to_string(), ino);
    }

    fn ensure_dir_chain(&mut self, segments: &[&str]) -> u64 {
        let mut cur = ROOT_INO;
        let now = now_ns();
        for seg in segments {
            if let Some(child_ino) = self.entry(cur, seg) {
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
            self.insert_entry(cur, (*seg).to_string(), dir_ino);
            cur = dir_ino;
        }
        cur
    }

    /// Walk `path` from the root, following each symbolic link inside the tree and no further:
    /// a `..` or a link's target that would leave the root is refused. A link at the end is
    /// followed only with `follow_final`. With `exclusive`, a last name that exists is refused.
    fn walk(&self, path: &str, follow_final: bool, exclusive: bool) -> Result<Walked, Errno> {
        let mut queue: VecDeque<String> = path
            .split('/')
            .filter(|s| !s.is_empty())
            .map(ToString::to_string)
            .collect();
        let mut stack: Vec<u64> = vec![ROOT_INO];
        let mut symlinks_followed = 0usize;

        while let Some(seg) = queue.pop_front() {
            if seg == "." {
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
            let child = match self.inodes.get(&cur) {
                Some(Inode {
                    kind: NodeKind::Dir(children),
                    ..
                }) => children.get(&seg).copied(),
                Some(_) => return Err(Errno::NotDir),
                None => return Err(Errno::NoEnt),
            };
            let is_last = queue.is_empty();
            let Some(child_ino) = child else {
                return Ok(Walked::Missing {
                    parent: cur,
                    name: seg,
                    last: is_last,
                });
            };
            if is_last && exclusive {
                return Err(Errno::Exist);
            }
            match self.inodes.get(&child_ino) {
                Some(Inode {
                    kind: NodeKind::Symlink(target),
                    ..
                }) => {
                    if is_last && !follow_final {
                        return Ok(Walked::Node(child_ino));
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
                    return Ok(Walked::Node(child_ino));
                }
                None => return Err(Errno::NoEnt),
            }
        }
        Ok(Walked::Node(*stack.last().unwrap()))
    }

    fn resolve_inode(&self, path: &str, follow_final: bool) -> Result<u64, Errno> {
        match self.walk(path, follow_final, false)? {
            Walked::Node(ino) => Ok(ino),
            Walked::Missing { .. } => Err(Errno::NoEnt),
        }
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

    /// The node an open of `path` reads or writes, made when the open may make it. A link at
    /// the end that the open does not follow is refused.
    fn resolve_for_open(
        &mut self,
        path: &str,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
    ) -> Result<u64, Errno> {
        let exclusive = open_flags.create && open_flags.exclusive;
        if path.is_empty() && exclusive {
            return Err(Errno::Exist);
        }
        match self.walk(path, follow_symlinks, exclusive)? {
            Walked::Node(ino) => match self.inodes.get(&ino).map(|n| &n.kind) {
                Some(NodeKind::Symlink(_)) => Err(Errno::Loop),
                _ => Ok(ino),
            },
            Walked::Missing { parent, name, last } => {
                if !last || !open_flags.create || folder_only {
                    return Err(Errno::NoEnt);
                }
                self.budget.reserve_name(name.len(), 0)?;
                let now = now_ns();
                let ino = self.alloc_inode(NodeKind::MemoryFile(Vec::new()), now);
                self.insert_entry(parent, name, ino);
                self.touch(parent, now);
                Ok(ino)
            }
        }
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
        guard.replace_file(parent_segs, leaf, NodeKind::MemoryFile(data), now_ns());
        guard.budget.force_add(data_cap);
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
        let mtim_ns = file
            .metadata()?
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos().min(u128::from(u64::MAX)) as u64)
            .unwrap_or(0);
        let segs = clean_segments(path);
        let Some((leaf, parent_segs)) = segs.split_last() else {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "host file path must not be empty",
            ));
        };
        let file = HostFile::new(file)?;
        let mut guard = self.inner.lock().unwrap();
        let kind = NodeKind::ReadOnlyHostFile(Arc::new(file));
        guard.replace_file(parent_segs, leaf, kind, mtim_ns);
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
        let ino = guard.resolve_for_open(path, folder_only, follow_symlinks, open_flags)?;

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
        let file = {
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
                NodeKind::ReadOnlyHostFile(file) => Arc::clone(file),
            }
        };

        let left = file.size().saturating_sub(offset);
        let mut out = vec![0u8; usize::try_from(left).map_or(max_bytes, |n| n.min(max_bytes))];
        let filled = file
            .read_at(offset, &mut out)
            .map_err(|e| FsError::errno(Errno::from_io_error(&e)))?;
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
        if guard.entry(parent_ino, &leaf).is_some() {
            return Err(FsError::errno(Errno::Exist));
        }
        guard.budget.reserve_name(leaf.len(), 0)?;
        let now = now_ns();
        let dir_ino =
            guard.alloc_inode_with_parent(NodeKind::Dir(BTreeMap::new()), Some(parent_ino), now);
        guard.insert_entry(parent_ino, leaf, dir_ino);
        guard.touch(parent_ino, now);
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
        let target_ino = guard.entry(parent_ino, &leaf).ok_or(Errno::NoEnt)?;
        if matches!(
            guard.inodes.get(&target_ino).map(|n| &n.kind),
            Some(NodeKind::Dir(_))
        ) {
            return Err(FsError::errno(Errno::IsDir));
        }
        let now = now_ns();
        guard.remove_entry(parent_ino, &leaf);
        guard.budget.release_name(leaf.len());
        guard.touch(parent_ino, now);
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
        let target_ino = guard.entry(parent_ino, &leaf).ok_or(Errno::NoEnt)?;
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
        guard.remove_entry(parent_ino, &leaf);
        guard.budget.release_name(leaf.len());
        guard.touch(parent_ino, now);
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

        let old_ino = guard.entry(old_parent, &old_leaf).ok_or(Errno::NoEnt)?;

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

        let existing_new = guard.entry(new_parent, &new_leaf);

        if let Some(target_ino) = existing_new {
            if target_ino == old_ino {
                return Ok(());
            }
            if guard.is_ancestor_of(target_ino, old_parent) {
                return Err(FsError::errno(Errno::NotEmpty));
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

        match existing_new {
            // The name that was there stays, for the file moved to it.
            Some(_) => guard.budget.release_name(old_leaf.len()),
            None => guard.budget.rename(old_leaf.len(), new_leaf.len())?,
        }
        let now = now_ns();
        guard.remove_entry(old_parent, &old_leaf);
        guard.touch(old_parent, now);
        guard.insert_entry(new_parent, new_leaf, old_ino);
        guard.touch(new_parent, now);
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
        if guard.entry(parent_ino, &leaf).is_some() {
            return Err(FsError::errno(Errno::Exist));
        }
        guard.budget.reserve_name(leaf.len(), target.len())?;
        let now = now_ns();
        let link_ino = guard.alloc_inode(NodeKind::Symlink(target.to_string()), now);
        guard.insert_entry(parent_ino, leaf, link_ino);
        guard.touch(parent_ino, now);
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
        if guard.entry(new_parent, &new_leaf).is_some() {
            return Err(FsError::errno(Errno::Exist));
        }
        guard.budget.reserve_name(new_leaf.len(), 0)?;
        let now = now_ns();
        if let Some(node) = guard.inodes.get_mut(&target_ino) {
            node.nlink += 1;
            node.ctim_ns = now;
        }
        guard.insert_entry(new_parent, new_leaf, target_ino);
        guard.touch(new_parent, now);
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
