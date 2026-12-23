#![forbid(unsafe_code)]
//! Read-only handle-based virtual directory tree over the files of a ZIP archive, which is read
//! from its host file as the program asks.

use crate::fs::{
    AccessMode, FdFlags, FsError, FsHandle, HandleFs, OpenFlags, OpenedHandle, StagedByteBudget,
    WriteTarget,
};
use crate::host_file::{ArchiveBytes, ArchiveReader, HostFile};
use crate::state::DEFAULT_MAX_STAGED_BYTES;
use crate::types::{DirEntry, DirPage, Errno, FileStat, FileType, MAX_NAME_BYTES, MAX_PATH_BYTES};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::io::{Read, Seek};
use std::path::Path;
use std::sync::{Arc, Mutex, Weak};
use zip::result::ZipError;
use zip::{CompressionMethod, ZipArchive};

/// How many folders an archive may have for each of its entries, past the first 1,000. A folder
/// that only a path names takes 2 bytes of the archive and about a hundred times that here, so
/// without a bound a small archive could take gigabytes.
const FOLDERS_FOR_AN_ENTRY: usize = 16;

#[derive(Clone, Copy)]
enum ZipNode {
    Dir,
    File { entry: usize, size: u64 },
}

/// A name in the folder at `dir`, and the node it is the name of.
struct ZipName {
    dir: usize,
    name: Box<str>,
    node: usize,
}

/// The files and folders of an archive. A node's place is its inode number less 1, and the
/// first is the root.
struct ZipTree {
    nodes: Vec<ZipNode>,
    /// The name of each node but the root, by its folder and then its name.
    names: Vec<ZipName>,
}

impl ZipTree {
    /// The place of the file or folder at `path`, relative to the root.
    fn find(&self, path: &str) -> Result<usize, Errno> {
        let mut at = 0;
        if path.is_empty() {
            return Ok(at);
        }
        for name in path.split('/') {
            if !matches!(self.nodes[at], ZipNode::Dir) {
                return Err(Errno::NotDir);
            }
            let found = (self.names).binary_search_by(|n| (n.dir, &*n.name).cmp(&(at, name)));
            at = self.names[found.map_err(|_| Errno::NoEnt)?].node;
        }
        Ok(at)
    }

    /// The names in the folder at `dir`, in order, from the first one past `after`.
    fn list(&self, dir: usize, after: Option<&str>) -> &[ZipName] {
        let from = self.names.partition_point(|n| match after {
            Some(after) => (n.dir, &*n.name) <= (dir, after),
            None => n.dir < dir,
        });
        let rest = &self.names[from..];
        &rest[..rest.partition_point(|n| n.dir == dir)]
    }

    fn file_type(&self, at: usize) -> FileType {
        match self.nodes[at] {
            ZipNode::Dir => FileType::Directory,
            ZipNode::File { .. } => FileType::RegularFile,
        }
    }

    fn stat(&self, at: usize) -> FileStat {
        match self.nodes[at] {
            ZipNode::Dir => FileStat::directory(ino(at), 0),
            ZipNode::File { size, .. } => FileStat::regular(ino(at), size, 0),
        }
    }
}

fn ino(at: usize) -> u64 {
    at as u64 + 1
}

/// A compressed file's bytes, held whole while the program has the file open.
struct Held {
    data: Vec<u8>,
    budget: StagedByteBudget,
}

impl Drop for Held {
    fn drop(&mut self) {
        self.budget.release(self.data.capacity());
    }
}

/// How an open file is read: from the archive where it lies, or from the bytes held.
enum OpenZipFile {
    Stored { start: u64 },
    Held(Arc<Held>),
}

struct OpenZipHandle {
    node: usize,
    /// None for a folder.
    file: Option<OpenZipFile>,
}

struct ZipHandleTable {
    next_handle: FsHandle,
    handles: BTreeMap<FsHandle, OpenZipHandle>,
    /// The compressed files that are open, by their node, so a second open holds no second copy.
    held: HashMap<usize, Weak<Held>>,
}

/// An archive and what it lists. Nothing changes it, so any number of mounts share one.
struct ReadArchive {
    bytes: Arc<ArchiveBytes>,
    /// Copied to read a file's header or its bytes. A copy shares the list and has a place of its
    /// own, so no reader waits for another.
    archive: ZipArchive<ArchiveReader>,
    tree: ZipTree,
}

/// Read-only virtual filesystem serving entries from a validated ZIP archive.
pub struct ZipFs {
    read: Arc<ReadArchive>,
    budget: StagedByteBudget,
    table: Mutex<ZipHandleTable>,
}

impl ZipFs {
    /// Parse and validate a ZIP archive from raw bytes into a read-only virtual filesystem.
    ///
    /// Rejects path traversal (`..`), leading `/`, `\0`, `\`, `:`, overly long names or paths,
    /// symbolic link entries, case-folded duplicate paths, and entries that are encrypted or
    /// compressed in a way it does not read.
    pub fn from_bytes(bytes: Vec<u8>) -> Result<Self, FsError> {
        Self::from_bytes_with_budget(bytes, StagedByteBudget::new(DEFAULT_MAX_STAGED_BYTES))
    }

    /// Parse and validate a ZIP archive using a shared `StagedByteBudget` to cap decompressed
    /// open-file buffers across the run.
    pub fn from_bytes_with_budget(
        bytes: Vec<u8>,
        budget: StagedByteBudget,
    ) -> Result<Self, FsError> {
        Self::over(ArchiveBytes::Memory(bytes), budget)
    }

    /// Open the ZIP archive at `path` on the host as [`ZipFs::from_bytes_with_budget`] does one
    /// in memory. The archive is read from its file for as long as this lives, and only its list
    /// of files and the compressed files the program has open are held in memory.
    #[doc(hidden)]
    pub fn from_host_path(path: &Path, budget: StagedByteBudget) -> Result<Self, FsError> {
        let host = |e: std::io::Error| FsError::fault(Errno::from_io_error(&e), e.to_string());
        let file = crate::open_readonly_host_file(path).map_err(host)?;
        // A device or a pipe has no size, and may never end.
        if !file.metadata().map_err(host)?.is_file() {
            return Err(FsError::fault(Errno::Inval, "not a regular file"));
        }
        Self::over(
            ArchiveBytes::File(HostFile::new(file).map_err(host)?),
            budget,
        )
    }

    fn over(bytes: ArchiveBytes, budget: StagedByteBudget) -> Result<Self, FsError> {
        let bytes = Arc::new(bytes);
        let archive =
            ZipArchive::new(ArchiveReader::new(Arc::clone(&bytes))).map_err(zip_error_to_fs)?;
        let tree = tree_of(&archive)?;
        let read = Arc::new(ReadArchive {
            bytes,
            archive,
            tree,
        });
        Ok(Self::of(read, budget))
    }

    fn of(read: Arc<ReadArchive>, budget: StagedByteBudget) -> Self {
        Self {
            read,
            budget,
            table: Mutex::new(ZipHandleTable {
                next_handle: 1,
                handles: BTreeMap::new(),
                held: HashMap::new(),
            }),
        }
    }

    /// The same archive for another run, whose open files and budget are its own. Neither the
    /// archive nor its list is read or held again.
    #[doc(hidden)]
    pub fn again(&self, budget: StagedByteBudget) -> Self {
        Self::of(Arc::clone(&self.read), budget)
    }

    /// Read a nested ZIP member from `outer_zip_path` and build a validated `ZipFs`.
    pub fn from_inner_member(outer_zip_path: &Path, member_name: &str) -> Result<Self, FsError> {
        Self::from_inner_member_with_budget(
            outer_zip_path,
            member_name,
            StagedByteBudget::new(DEFAULT_MAX_STAGED_BYTES),
        )
    }

    /// Read a nested ZIP member from `outer_zip_path` with a shared `StagedByteBudget`.
    pub fn from_inner_member_with_budget(
        outer_zip_path: &Path,
        member_name: &str,
        budget: StagedByteBudget,
    ) -> Result<Self, FsError> {
        let file = crate::open_readonly_host_file(outer_zip_path)
            .map_err(|e| FsError::errno(Errno::from_io_error(&e)))?;
        Self::from_inner_member_of(file, member_name, budget)
    }

    /// Read a nested ZIP member from the outer archive `outer`, already open, with a shared
    /// `StagedByteBudget`.
    #[doc(hidden)]
    pub fn from_inner_member_of<R: Read + Seek>(
        outer: R,
        member_name: &str,
        budget: StagedByteBudget,
    ) -> Result<Self, FsError> {
        let mut outer = ZipArchive::new(outer).map_err(zip_error_to_fs)?;
        let inner_entry = outer.by_name(member_name).map_err(zip_error_to_fs)?;
        let claimed = inner_entry.size();
        let mut inner_bytes = Vec::with_capacity(set_aside(claimed));
        // One byte past the claim is enough to find it false.
        inner_entry
            .take(claimed.saturating_add(1))
            .read_to_end(&mut inner_bytes)
            .map_err(|e| FsError::errno(Errno::from_io_error(&e)))?;
        if inner_bytes.len() as u64 != claimed {
            return Err(FsError::fault(
                Errno::Inval,
                format!("zip entry `{member_name}` does not hold the {claimed} bytes it claims"),
            ));
        }
        Self::from_bytes_with_budget(inner_bytes, budget)
    }

    /// Replace this `ZipFs`'s decompression buffer budget before mounting it into a run.
    pub fn with_budget(mut self, budget: StagedByteBudget) -> Self {
        self.budget = budget;
        self
    }

    pub fn into_arc(self) -> Arc<dyn HandleFs> {
        Arc::new(self)
    }

    /// The bytes of the compressed entry `entry`, which claims to hold `claimed`. A program is
    /// told ENOMEM when there is no room for them: the file is not too large in itself, and it
    /// can be opened once another is closed.
    fn decompress(&self, entry: usize, claimed: u64) -> Result<Held, FsError> {
        let room = self.budget.remaining();
        if claimed > room as u64 {
            return Err(FsError::errno(Errno::NoMem));
        }
        let mut archive = self.read.archive.clone();
        let entry = archive.by_index(entry).map_err(zip_error_to_fs)?;
        let mut data = Vec::with_capacity(set_aside(claimed).min(room));
        entry
            .take((room as u64).saturating_add(1))
            .read_to_end(&mut data)
            .map_err(|e| FsError::fault(Errno::Io, e.to_string()))?;
        data.shrink_to_fit();
        if !self.budget.try_reserve(data.capacity()) {
            return Err(FsError::errno(Errno::NoMem));
        }
        Ok(Held {
            data,
            budget: self.budget.clone(),
        })
    }

    /// Where the bytes of the entry `entry` lie in the archive when they are stored as they are,
    /// or `None` when they are compressed.
    fn stored_at(&self, entry: usize, size: u64) -> Result<Option<u64>, FsError> {
        let mut archive = self.read.archive.clone();
        let entry = archive.by_index(entry).map_err(zip_error_to_fs)?;
        if entry.compression() != CompressionMethod::Stored {
            return Ok(None);
        }
        let start = entry.data_start().filter(|start| {
            let end = start.checked_add(size);
            entry.compressed_size() == size && end.is_some_and(|end| end <= self.read.bytes.len())
        });
        match start {
            Some(start) => Ok(Some(start)),
            None => Err(FsError::fault(
                Errno::Inval,
                format!("the archive does not hold the {size} bytes the zip entry claims"),
            )),
        }
    }

    /// Open the file at the node `node` for reading.
    fn open_file(
        &self,
        table: &mut ZipHandleTable,
        node: usize,
        entry: usize,
        size: u64,
    ) -> Result<OpenZipFile, FsError> {
        if let Some(held) = table.held.get(&node).and_then(Weak::upgrade) {
            return Ok(OpenZipFile::Held(held));
        }
        if let Some(start) = self.stored_at(entry, size)? {
            return Ok(OpenZipFile::Stored { start });
        }
        let held = Arc::new(self.decompress(entry, size)?);
        table.held.insert(node, Arc::downgrade(&held));
        Ok(OpenZipFile::Held(held))
    }
}

impl HandleFs for ZipFs {
    fn open(
        &self,
        path: &str,
        folder_only: bool,
        _follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Result<OpenedHandle, FsError> {
        if access.allows_write() || open_flags.create || open_flags.truncate || fd_flags.append {
            return Err(FsError::errno(Errno::Perm));
        }
        let node = self.read.tree.find(path)?;
        let mut table = self.table.lock().unwrap();
        let file = match self.read.tree.nodes[node] {
            ZipNode::Dir => None,
            ZipNode::File { .. } if folder_only => return Err(FsError::errno(Errno::NotDir)),
            ZipNode::File { entry, size } => Some(self.open_file(&mut table, node, entry, size)?),
        };
        let handle = table.next_handle;
        table.next_handle += 1;
        table.handles.insert(handle, OpenZipHandle { node, file });
        Ok(OpenedHandle {
            handle,
            stat: self.read.tree.stat(node),
        })
    }

    fn read_at(&self, handle: FsHandle, offset: u64, max_bytes: usize) -> Result<Vec<u8>, FsError> {
        let table = self.table.lock().unwrap();
        let open = table.handles.get(&handle).ok_or(Errno::Badf)?;
        match &open.file {
            None => Err(FsError::errno(Errno::IsDir)),
            Some(OpenZipFile::Held(held)) => {
                let data = &held.data;
                let start = usize::try_from(offset).map_or(data.len(), |at| at.min(data.len()));
                let end = start.saturating_add(max_bytes).min(data.len());
                Ok(data[start..end].to_vec())
            }
            Some(OpenZipFile::Stored { start }) => {
                let left = self.read.tree.stat(open.node).size.saturating_sub(offset);
                let count = usize::try_from(left).map_or(max_bytes, |left| left.min(max_bytes));
                let mut read = vec![0u8; count];
                // Past the end nothing is left, so the sum is within the archive.
                let filled = match count {
                    0 => 0,
                    _ => self
                        .read
                        .bytes
                        .read_at(start + offset, &mut read)
                        .map_err(|e| FsError::errno(Errno::from_io_error(&e)))?,
                };
                read.truncate(filled);
                Ok(read)
            }
        }
    }

    fn write(&self, _handle: FsHandle, _target: WriteTarget, _data: &[u8]) -> Result<u64, FsError> {
        Err(FsError::errno(Errno::Perm))
    }

    fn set_size(&self, _handle: FsHandle, _size: u64) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }

    fn set_flags(&self, handle: FsHandle, fd_flags: FdFlags) -> Result<(), FsError> {
        let table = self.table.lock().unwrap();
        let _ = table.handles.get(&handle).ok_or(Errno::Badf)?;
        if fd_flags.append {
            return Err(FsError::errno(Errno::Perm));
        }
        Ok(())
    }

    fn stat_handle(&self, handle: FsHandle) -> Result<FileStat, FsError> {
        let table = self.table.lock().unwrap();
        let open = table.handles.get(&handle).ok_or(Errno::Badf)?;
        Ok(self.read.tree.stat(open.node))
    }

    fn sync(&self, handle: FsHandle, _data_only: bool) -> Result<(), FsError> {
        let table = self.table.lock().unwrap();
        let _ = table.handles.get(&handle).ok_or(Errno::Badf)?;
        Ok(())
    }

    fn close(&self, handle: FsHandle, _commit: bool) -> Result<(), FsError> {
        let mut table = self.table.lock().unwrap();
        let closed = table.handles.remove(&handle).ok_or(Errno::Badf)?;
        if let Some(OpenZipFile::Held(held)) = closed.file
            && Arc::strong_count(&held) == 1
        {
            table.held.remove(&closed.node);
        }
        Ok(())
    }

    fn readdir_page(
        &self,
        handle: FsHandle,
        cursor: Option<&str>,
        max_entries: usize,
    ) -> Result<DirPage, FsError> {
        let node = {
            let table = self.table.lock().unwrap();
            table.handles.get(&handle).ok_or(Errno::Badf)?.node
        };
        if !matches!(self.read.tree.nodes[node], ZipNode::Dir) {
            return Err(FsError::errno(Errno::NotDir));
        }
        let rest = self.read.tree.list(node, cursor);
        let page = &rest[..rest.len().min(max_entries.max(1))];
        let entries: Vec<_> = page
            .iter()
            .map(|found| DirEntry {
                name: found.name.to_string(),
                file_type: self.read.tree.file_type(found.node),
                ino: ino(found.node),
            })
            .collect();
        let next_cursor = match page.last() {
            Some(last) if page.len() < rest.len() => Some(last.name.to_string()),
            _ => None,
        };
        Ok(DirPage {
            entries,
            next_cursor,
        })
    }

    fn stat_path(&self, path: &str, _follow_symlinks: bool) -> Result<FileStat, FsError> {
        Ok(self.read.tree.stat(self.read.tree.find(path)?))
    }

    fn mkdir(&self, _path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }

    fn unlink(&self, _path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }

    fn rmdir(&self, _path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }

    fn rename(&self, _old_path: &str, _new_path: &str) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }
}

/// The files and folders an archive lists, each checked. Its files are not read.
fn tree_of<R: Read + Seek>(archive: &ZipArchive<R>) -> Result<ZipTree, FsError> {
    let mut tree = ZipTree {
        nodes: vec![ZipNode::Dir],
        names: Vec::new(),
    };
    // Each node by its folder and its name with the letters' case folded.
    let mut seen: HashMap<(usize, Box<str>), usize> = HashMap::new();
    // The folders the archive has an entry for. A folder may only be named in the paths of its
    // files.
    let mut listed: HashSet<usize> = HashSet::new();
    let most_folders = 1000 + FOLDERS_FOR_AN_ENTRY * archive.len();
    let mut folders = 0;
    for index in 0..archive.len() {
        let entry = archive.by_index_data(index).map_err(zip_error_to_fs)?;
        let raw = entry.name().map_err(zip_error_to_fs)?;
        if entry
            .unix_mode()
            .is_some_and(|mode| mode & 0o170000 == 0o120000)
        {
            return Err(FsError::fault(
                Errno::Perm,
                format!("zip entry `{raw}` is a symbolic link"),
            ));
        }
        let mut parents = validate_zip_entry_name(&raw)?;
        let is_dir = entry.is_dir() || raw.ends_with('/');
        let leaf = if is_dir { None } else { parents.pop() };

        let mut dir = 0;
        for (depth, name) in parents.iter().enumerate() {
            let place = (dir, Box::from(name.to_lowercase()));
            dir = match seen.get(&place) {
                None => {
                    folders += 1;
                    if folders > most_folders {
                        return Err(invalid(format!(
                            "the zip archive names more than {most_folders} folders for its {} \
                             entries",
                            archive.len()
                        )));
                    }
                    tree.add(&mut seen, place, name, ZipNode::Dir)
                }
                Some(&at) if *tree.names[at - 1].name != **name => {
                    let (path, spelled) = both_paths(&parents[..depth], name, &tree.names[at - 1]);
                    return Err(invalid(format!(
                        "case-folded duplicate zip path `{path}` collides with `{spelled}`"
                    )));
                }
                Some(&at) if matches!(tree.nodes[at], ZipNode::Dir) => at,
                Some(_) => {
                    return Err(invalid(format!(
                        "zip path `{}` collides with a file entry",
                        parents[..=depth].join("/")
                    )));
                }
            };
        }
        let Some(leaf) = leaf else {
            if dir != 0 && !listed.insert(dir) {
                return Err(invalid(format!(
                    "duplicate zip directory entry `{}`",
                    parents.join("/")
                )));
            }
            continue;
        };
        let place = (dir, Box::from(leaf.to_lowercase()));
        if let Some(&at) = seen.get(&place) {
            let (path, spelled) = both_paths(&parents, leaf, &tree.names[at - 1]);
            return Err(invalid(format!(
                "case-folded duplicate zip entry `{path}` collides with `{spelled}`"
            )));
        }
        if entry.encrypted() {
            return Err(invalid(format!("zip entry `{raw}` is encrypted")));
        }
        if !zip::SUPPORTED_COMPRESSION_METHODS.contains(&entry.compression()) {
            return Err(invalid(format!(
                "zip entry `{raw}` is compressed in a way wasiverse does not read: {}",
                entry.compression()
            )));
        }
        let file = ZipNode::File {
            entry: index,
            size: entry.size(),
        };
        tree.add(&mut seen, place, leaf, file);
    }
    drop(seen);
    (tree.names).sort_unstable_by(|a, b| (a.dir, &*a.name).cmp(&(b.dir, &*b.name)));
    tree.names.shrink_to_fit();
    tree.nodes.shrink_to_fit();
    Ok(tree)
}

impl ZipTree {
    /// Add `node` as `name`, at the place `seen` finds it by, and give its own place. Until the
    /// names are sorted, a node's name lies one before the node.
    fn add(
        &mut self,
        seen: &mut HashMap<(usize, Box<str>), usize>,
        place: (usize, Box<str>),
        name: &str,
        node: ZipNode,
    ) -> usize {
        let at = self.nodes.len();
        self.nodes.push(node);
        self.names.push(ZipName {
            dir: place.0,
            name: name.into(),
            node: at,
        });
        seen.insert(place, at);
        at
    }
}

/// The paths of `name` and of `other`, both in the folder that `parents` name.
fn both_paths(parents: &[&str], name: &str, other: &ZipName) -> (String, String) {
    let path_of = |name| [parents, &[name]].concat().join("/");
    (path_of(name), path_of(&other.name))
}

fn invalid(why: String) -> FsError {
    FsError::fault(Errno::Inval, why)
}

fn validate_zip_entry_name(raw: &str) -> Result<Vec<&str>, FsError> {
    if raw.len() > MAX_PATH_BYTES {
        return Err(FsError::fault(
            Errno::NameTooLong,
            "zip entry path exceeds maximum length",
        ));
    }
    if raw.contains('\0') || raw.contains('\\') || raw.contains(':') {
        return Err(FsError::fault(
            Errno::Inval,
            format!("zip entry `{raw}` contains disallowed characters"),
        ));
    }
    if raw.starts_with('/') {
        return Err(FsError::fault(
            Errno::Perm,
            format!("zip entry `{raw}` must not be absolute"),
        ));
    }
    let mut parts = Vec::new();
    let mut total_len = 0usize;
    for seg in raw.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            return Err(FsError::fault(
                Errno::Perm,
                format!("zip entry `{raw}` contains path traversal"),
            ));
        }
        if seg.len() > MAX_NAME_BYTES {
            return Err(FsError::fault(
                Errno::NameTooLong,
                format!("zip entry segment `{seg}` exceeds maximum length"),
            ));
        }
        if !parts.is_empty() {
            total_len += 1;
        }
        total_len += seg.len();
        if total_len > MAX_PATH_BYTES {
            return Err(FsError::fault(
                Errno::NameTooLong,
                "zip entry normalized path exceeds maximum length",
            ));
        }
        parts.push(seg);
    }
    Ok(parts)
}

/// The memory set aside before an entry is read. An archive can claim any size for an entry, so
/// past 1 MiB memory is taken only as the bytes come.
fn set_aside(claimed: u64) -> usize {
    claimed.min(1024 * 1024) as usize
}

fn zip_error_to_fs(err: ZipError) -> FsError {
    match err {
        ZipError::FileNotFound => FsError::errno(Errno::NoEnt),
        ZipError::Io(e) => FsError::errno(Errno::from_io_error(&e)),
        other => FsError::fault(Errno::Inval, other.to_string()),
    }
}
