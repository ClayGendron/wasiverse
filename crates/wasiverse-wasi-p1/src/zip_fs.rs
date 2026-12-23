#![forbid(unsafe_code)]
//! Read-only handle-based virtual directory tree backed by an in-memory ZIP archive.

use crate::fs::{
    AccessMode, FdFlags, FsError, FsHandle, HandleFs, OpenFlags, OpenedHandle, StagedByteBudget,
    WriteTarget,
};
use crate::state::DEFAULT_MAX_STAGED_BYTES;
use crate::types::{DirEntry, DirPage, Errno, FileStat, FileType, MAX_NAME_BYTES, MAX_PATH_BYTES};
use std::collections::{BTreeMap, HashMap};
use std::io::{Cursor, Read, Seek};
use std::ops::Bound;
use std::path::Path;
use std::sync::{Arc, Mutex};
use zip::CompressionMethod;
use zip::ZipArchive;
use zip::result::ZipError;

const ROOT_INO: u64 = 1;

#[derive(Debug, Clone)]
enum ZipNode {
    Dir {
        ino: u64,
        children: BTreeMap<String, String>,
    },
    File {
        ino: u64,
        entry_index: usize,
        size: u64,
        stored_range: Option<(usize, usize)>,
        mtim_ns: u64,
    },
}

impl ZipNode {
    fn ino(&self) -> u64 {
        match self {
            Self::Dir { ino, .. } | Self::File { ino, .. } => *ino,
        }
    }

    fn file_type(&self) -> FileType {
        match self {
            Self::Dir { .. } => FileType::Directory,
            Self::File { .. } => FileType::RegularFile,
        }
    }

    fn to_stat(&self) -> FileStat {
        match self {
            Self::Dir { ino, .. } => FileStat::directory(*ino, 0),
            Self::File {
                ino, size, mtim_ns, ..
            } => FileStat::regular(*ino, *size, *mtim_ns),
        }
    }
}

enum OpenZipHandle {
    Dir {
        path: String,
        stat: FileStat,
    },
    StoredFile {
        start: usize,
        end: usize,
        stat: FileStat,
    },
    BufferedFile {
        data: Vec<u8>,
        stat: FileStat,
    },
}

struct ZipHandleTable {
    next_handle: FsHandle,
    handles: BTreeMap<FsHandle, OpenZipHandle>,
}

/// Read-only virtual filesystem serving entries from a validated ZIP archive.
pub struct ZipFs {
    archive_bytes: Arc<Vec<u8>>,
    nodes: BTreeMap<String, ZipNode>,
    budget: StagedByteBudget,
    handles: Mutex<ZipHandleTable>,
}

impl Drop for ZipFs {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.handles.lock() {
            for (_, h) in std::mem::take(&mut guard.handles) {
                if let OpenZipHandle::BufferedFile { data, .. } = h {
                    self.budget.release(data.capacity());
                }
            }
        }
    }
}

impl ZipFs {
    /// Parse and validate a ZIP archive from raw bytes into a read-only virtual filesystem.
    ///
    /// Rejects path traversal (`..`), leading `/`, `\0`, `\`, `:`, overly long names or paths,
    /// symbolic link entries, and case-folded duplicate paths.
    pub fn from_bytes(bytes: Vec<u8>) -> Result<Self, FsError> {
        Self::from_bytes_with_budget(bytes, StagedByteBudget::new(DEFAULT_MAX_STAGED_BYTES))
    }

    /// Parse and validate a ZIP archive using a shared `StagedByteBudget` to cap decompressed
    /// open-file buffers across the run.
    pub fn from_bytes_with_budget(
        bytes: Vec<u8>,
        budget: StagedByteBudget,
    ) -> Result<Self, FsError> {
        let mut archive =
            ZipArchive::new(Cursor::new(bytes.as_slice())).map_err(zip_error_to_fs)?;
        let mut nodes: BTreeMap<String, ZipNode> = BTreeMap::new();
        nodes.insert(
            String::new(),
            ZipNode::Dir {
                ino: ROOT_INO,
                children: BTreeMap::new(),
            },
        );

        let mut next_ino = ROOT_INO + 1;
        // Maps case-folded path -> (canonical path, is_explicit_dir_or_file_entry).
        let mut seen_folded: HashMap<String, (String, bool)> = HashMap::new();
        seen_folded.insert(String::new(), (String::new(), true));

        for idx in 0..archive.len() {
            let entry = archive.by_index(idx).map_err(zip_error_to_fs)?;
            let raw_name = entry.name().map_err(zip_error_to_fs)?;
            let is_dir_entry = entry.is_dir() || raw_name.ends_with('/');

            if let Some(mode) = entry.unix_mode()
                && (mode & 0o170000) == 0o120000
            {
                return Err(FsError::fault(
                    Errno::Perm,
                    format!("zip entry `{raw_name}` is a symbolic link"),
                ));
            }

            let segments = validate_zip_entry_name(&raw_name)?;
            if segments.is_empty() {
                continue;
            }

            // Ensure all parent directories exist and have no case-folding collision.
            let parent_count = if is_dir_entry {
                segments.len()
            } else {
                segments.len() - 1
            };
            let mut cur_path = String::new();
            for seg in &segments[..parent_count] {
                let next_path = if cur_path.is_empty() {
                    seg.to_string()
                } else {
                    format!("{cur_path}/{seg}")
                };
                let folded = next_path.to_lowercase();
                if let Some((canonical, _)) = seen_folded.get(&folded) {
                    if canonical != &next_path {
                        return Err(FsError::fault(
                            Errno::Inval,
                            format!(
                                "case-folded duplicate zip path `{next_path}` collides with `{canonical}`"
                            ),
                        ));
                    }
                    if !matches!(nodes.get(&next_path), Some(ZipNode::Dir { .. })) {
                        return Err(FsError::fault(
                            Errno::Inval,
                            format!("zip path `{next_path}` collides with a file entry"),
                        ));
                    }
                } else {
                    let ino = next_ino;
                    next_ino += 1;
                    seen_folded.insert(folded, (next_path.clone(), false));
                    nodes.insert(
                        next_path.clone(),
                        ZipNode::Dir {
                            ino,
                            children: BTreeMap::new(),
                        },
                    );
                    if let Some(ZipNode::Dir { children, .. }) = nodes.get_mut(&cur_path) {
                        children.insert((*seg).to_string(), next_path.clone());
                    }
                }
                cur_path = next_path;
            }

            if is_dir_entry {
                let folded = cur_path.to_lowercase();
                if let Some((canonical, explicit)) = seen_folded.get_mut(&folded) {
                    if canonical != &cur_path || *explicit {
                        return Err(FsError::fault(
                            Errno::Inval,
                            format!("duplicate zip directory entry `{cur_path}`"),
                        ));
                    }
                    *explicit = true;
                }
                continue;
            }

            let leaf = segments[segments.len() - 1];
            let full_path = if cur_path.is_empty() {
                leaf.to_string()
            } else {
                format!("{cur_path}/{leaf}")
            };
            let folded = full_path.to_lowercase();
            if let Some((canonical, _)) = seen_folded.get(&folded) {
                return Err(FsError::fault(
                    Errno::Inval,
                    format!(
                        "case-folded duplicate zip entry `{full_path}` collides with `{canonical}`"
                    ),
                ));
            }
            seen_folded.insert(folded, (full_path.clone(), true));

            let size = entry.size();
            let stored_range = if entry.compression() == CompressionMethod::Stored {
                let start = entry.data_start().and_then(|at| usize::try_from(at).ok());
                let len = usize::try_from(size).ok();
                match (start, len) {
                    (Some(s), Some(l)) => s
                        .checked_add(l)
                        .filter(|&e| e <= bytes.len())
                        .map(|e| (s, e)),
                    _ => None,
                }
            } else {
                None
            };
            let ino = next_ino;
            next_ino += 1;
            nodes.insert(
                full_path.clone(),
                ZipNode::File {
                    ino,
                    entry_index: idx,
                    size,
                    stored_range,
                    mtim_ns: 0,
                },
            );
            if let Some(ZipNode::Dir { children, .. }) = nodes.get_mut(&cur_path) {
                children.insert(leaf.to_string(), full_path);
            }
        }

        drop(archive);
        Ok(Self {
            archive_bytes: Arc::new(bytes),
            nodes,
            budget,
            handles: Mutex::new(ZipHandleTable {
                next_handle: 1,
                handles: BTreeMap::new(),
            }),
        })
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

    /// The failure of an open that has no room to hold a compressed file of `size` bytes. The
    /// program gets ENOMEM, since the file is not too large in itself: the room the mounts held
    /// in memory share is used up. It is a fault, so the caller reads why in the run's record.
    fn no_room(&self, size: u64) -> FsError {
        FsError::fault(
            Errno::NoMem,
            format!(
                "no room to hold its {size} bytes: the mounts held in memory hold {} of the {} \
                 bytes they may",
                self.budget.used(),
                self.budget.limit()
            ),
        )
    }

    fn decompress_entry(&self, entry_index: usize, expected_size: u64) -> Result<Vec<u8>, FsError> {
        let remaining = self.budget.remaining();
        if expected_size > remaining as u64 {
            return Err(self.no_room(expected_size));
        }
        let mut archive =
            ZipArchive::new(Cursor::new(self.archive_bytes.as_slice())).map_err(zip_error_to_fs)?;
        let entry = archive.by_index(entry_index).map_err(zip_error_to_fs)?;
        let mut out = Vec::with_capacity(set_aside(expected_size).min(remaining));
        let max_read = (remaining as u64).saturating_add(1);
        entry
            .take(max_read)
            .read_to_end(&mut out)
            .map_err(|e| FsError::errno(Errno::from_io_error(&e)))?;
        if out.len() > remaining {
            return Err(self.no_room(out.len() as u64));
        }
        out.shrink_to_fit();
        if !self.budget.try_reserve(out.capacity()) {
            return Err(self.no_room(out.capacity() as u64));
        }
        Ok(out)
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
        let node = self.nodes.get(path).ok_or(Errno::NoEnt)?;
        let stat = node.to_stat();
        let entry = match node {
            ZipNode::Dir { .. } => OpenZipHandle::Dir {
                path: path.to_string(),
                stat: stat.clone(),
            },
            ZipNode::File {
                entry_index,
                size,
                stored_range,
                ..
            } => {
                if folder_only {
                    return Err(FsError::errno(Errno::NotDir));
                }
                if let Some((start, end)) = *stored_range {
                    OpenZipHandle::StoredFile {
                        start,
                        end,
                        stat: stat.clone(),
                    }
                } else {
                    let data = self.decompress_entry(*entry_index, *size)?;
                    OpenZipHandle::BufferedFile {
                        data,
                        stat: stat.clone(),
                    }
                }
            }
        };

        let mut guard = self.handles.lock().unwrap();
        let handle = guard.next_handle;
        guard.next_handle += 1;
        guard.handles.insert(handle, entry);
        Ok(OpenedHandle { handle, stat })
    }

    fn read_at(&self, handle: FsHandle, offset: u64, max_bytes: usize) -> Result<Vec<u8>, FsError> {
        let guard = self.handles.lock().unwrap();
        let entry = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        let slice = match entry {
            OpenZipHandle::Dir { .. } => return Err(FsError::errno(Errno::IsDir)),
            OpenZipHandle::StoredFile { start, end, .. } => &self.archive_bytes[*start..*end],
            OpenZipHandle::BufferedFile { data, .. } => data.as_slice(),
        };
        let Ok(off) = usize::try_from(offset) else {
            return Ok(Vec::new());
        };
        if off >= slice.len() || max_bytes == 0 {
            return Ok(Vec::new());
        }
        let end = off.saturating_add(max_bytes).min(slice.len());
        Ok(slice[off..end].to_vec())
    }

    fn write(&self, _handle: FsHandle, _target: WriteTarget, _data: &[u8]) -> Result<u64, FsError> {
        Err(FsError::errno(Errno::Perm))
    }

    fn set_size(&self, _handle: FsHandle, _size: u64) -> Result<(), FsError> {
        Err(FsError::errno(Errno::Perm))
    }

    fn set_flags(&self, handle: FsHandle, fd_flags: FdFlags) -> Result<(), FsError> {
        let guard = self.handles.lock().unwrap();
        let _ = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        if fd_flags.append {
            return Err(FsError::errno(Errno::Perm));
        }
        Ok(())
    }

    fn stat_handle(&self, handle: FsHandle) -> Result<FileStat, FsError> {
        let guard = self.handles.lock().unwrap();
        let entry = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        let stat = match entry {
            OpenZipHandle::Dir { stat, .. }
            | OpenZipHandle::StoredFile { stat, .. }
            | OpenZipHandle::BufferedFile { stat, .. } => stat.clone(),
        };
        Ok(stat)
    }

    fn sync(&self, handle: FsHandle, _data_only: bool) -> Result<(), FsError> {
        let guard = self.handles.lock().unwrap();
        let _ = guard.handles.get(&handle).ok_or(Errno::Badf)?;
        Ok(())
    }

    fn close(&self, handle: FsHandle, _commit: bool) -> Result<(), FsError> {
        let removed = {
            let mut guard = self.handles.lock().unwrap();
            guard.handles.remove(&handle).ok_or(Errno::Badf)?
        };
        if let OpenZipHandle::BufferedFile { data, .. } = removed {
            let cap = data.capacity();
            drop(data);
            self.budget.release(cap);
        }
        Ok(())
    }

    fn readdir_page(
        &self,
        handle: FsHandle,
        cursor: Option<&str>,
        max_entries: usize,
    ) -> Result<DirPage, FsError> {
        let dir_path = {
            let guard = self.handles.lock().unwrap();
            match guard.handles.get(&handle) {
                Some(OpenZipHandle::Dir { path, .. }) => path.clone(),
                Some(_) => return Err(FsError::errno(Errno::NotDir)),
                None => return Err(FsError::errno(Errno::Badf)),
            }
        };
        let children = match self.nodes.get(&dir_path) {
            Some(ZipNode::Dir { children, .. }) => children,
            _ => return Err(FsError::errno(Errno::NotDir)),
        };

        let take = max_entries.max(1);
        let mut iter: Box<dyn Iterator<Item = (&String, &String)> + '_> = match cursor {
            None => Box::new(children.iter()),
            Some(c) => Box::new(children.range::<str, _>((Bound::Excluded(c), Bound::Unbounded))),
        };
        let mut entries = Vec::with_capacity(take.min(children.len()));
        for (name, full_path) in iter.by_ref().take(take) {
            if let Some(child) = self.nodes.get(full_path) {
                entries.push(DirEntry {
                    name: name.clone(),
                    file_type: child.file_type(),
                    ino: child.ino(),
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

    fn stat_path(&self, path: &str, _follow_symlinks: bool) -> Result<FileStat, FsError> {
        let node = self.nodes.get(path).ok_or(Errno::NoEnt)?;
        Ok(node.to_stat())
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
