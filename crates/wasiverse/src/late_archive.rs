//! A program's library archive, mounted unread.

use std::collections::BTreeMap;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::sync::{Arc, Mutex, OnceLock, PoisonError};

use wasiverse_store::DownloadedFile;
use wasiverse_wasi_p1::{
    AccessMode, DirPage, FdFlags, FileStat, FsError, FsHandle, HandleFs, OpenFlags, OpenedHandle,
    StagedByteBudget, WriteTarget, ZipFs,
};

type ReadArchive = Box<dyn Fn() -> Result<ZipFs, FsError> + Send>;

/// An archive that is read when the program first asks for a file in it. Reading one takes longer
/// than most small programs run, and most of them open no file in it. One that cannot be read
/// fails that file call, and the next call tries again, since a process with no open file to
/// spare soon has one.
pub(crate) struct LateArchive {
    read: Mutex<ReadArchive>,
    archive: OnceLock<ZipFs>,
}

impl LateArchive {
    pub(crate) fn mount(
        read: impl Fn() -> Result<ZipFs, FsError> + Send + 'static,
    ) -> Arc<dyn HandleFs> {
        Arc::new(Self {
            read: Mutex::new(Box::new(read)),
            archive: OnceLock::new(),
        })
    }

    fn archive(&self) -> Result<&ZipFs, FsError> {
        if let Some(archive) = self.archive.get() {
            return Ok(archive);
        }
        let read = self.read.lock().unwrap_or_else(PoisonError::into_inner);
        // Another thread may have read it meanwhile.
        if let Some(archive) = self.archive.get() {
            return Ok(archive);
        }
        let archive = read()?;
        Ok(self.archive.get_or_init(|| archive))
    }
}

/// An archive this process has read, once a run or a session has asked for it.
type Kept = Arc<Mutex<Option<ZipFs>>>;

/// The archives in the programs' libraries that this process has read, each by its library's pin
/// and its name there. To read one takes milliseconds and holds it whole, and no program can
/// change it, so every run and session is served the same one.
static KEPT: Mutex<BTreeMap<(String, &str), Kept>> = Mutex::new(BTreeMap::new());

/// The archive `name` of the library file `library`, with a budget of the caller's own for the
/// files its program opens. `read` reads it from the library's file, which is kept only when the
/// file is still the one that matched its pin. `None` when the file is not, or cannot be read.
pub(crate) fn kept_archive(
    library: &DownloadedFile,
    name: &'static str,
    budget: &StagedByteBudget,
    read: impl FnOnce(&std::fs::File) -> Option<ZipFs>,
) -> Option<ZipFs> {
    let kept = KEPT
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .entry((library.sha256.clone(), name))
        .or_default()
        .clone();
    // Those that ask for it meanwhile wait, since each would read the same.
    let mut kept = kept.lock().unwrap_or_else(PoisonError::into_inner);
    if kept.is_none() {
        *kept = wasiverse_store::read_as_checked(library, read);
    }
    kept.as_ref().map(|archive| archive.again(budget.clone()))
}

/// A file that another mount serves, read from its first byte through the handle that mount has
/// on it. An archive inside such a file needs no handle of its own.
pub(crate) struct ServedFile {
    fs: Arc<dyn HandleFs>,
    handle: FsHandle,
    size: u64,
    at: u64,
}

impl ServedFile {
    pub(crate) fn open(fs: Arc<dyn HandleFs>, path: &str) -> Result<BufReader<Self>, FsError> {
        let opened = fs.open(
            path,
            false,
            true,
            OpenFlags::default(),
            AccessMode::ReadOnly,
            FdFlags::default(),
        )?;
        let file = Self {
            fs,
            handle: opened.handle,
            size: opened.stat.size,
            at: 0,
        };
        // Each read of the mount copies, and a list of an archive's files is read in many small
        // parts.
        Ok(BufReader::with_capacity(64 * 1024, file))
    }
}

impl Read for ServedFile {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let read = self
            .fs
            .read_at(self.handle, self.at, buf.len())
            .map_err(|e| std::io::Error::other(e.message))?;
        buf[..read.len()].copy_from_slice(&read);
        self.at += read.len() as u64;
        Ok(read.len())
    }
}

impl Seek for ServedFile {
    fn seek(&mut self, to: SeekFrom) -> std::io::Result<u64> {
        let (from, by) = match to {
            SeekFrom::Start(at) => (at, 0),
            SeekFrom::End(by) => (self.size, by),
            SeekFrom::Current(by) => (self.at, by),
        };
        self.at = from
            .checked_add_signed(by)
            .ok_or(std::io::ErrorKind::InvalidInput)?;
        Ok(self.at)
    }
}

impl Drop for ServedFile {
    fn drop(&mut self) {
        let _ = self.fs.close(self.handle, false);
    }
}

impl HandleFs for LateArchive {
    fn open(
        &self,
        path: &str,
        folder_only: bool,
        follow_symlinks: bool,
        open_flags: OpenFlags,
        access: AccessMode,
        fd_flags: FdFlags,
    ) -> Result<OpenedHandle, FsError> {
        self.archive()?.open(
            path,
            folder_only,
            follow_symlinks,
            open_flags,
            access,
            fd_flags,
        )
    }

    fn read_at(&self, handle: FsHandle, offset: u64, max_bytes: usize) -> Result<Vec<u8>, FsError> {
        self.archive()?.read_at(handle, offset, max_bytes)
    }

    fn write(&self, handle: FsHandle, target: WriteTarget, data: &[u8]) -> Result<u64, FsError> {
        self.archive()?.write(handle, target, data)
    }

    fn set_size(&self, handle: FsHandle, size: u64) -> Result<(), FsError> {
        self.archive()?.set_size(handle, size)
    }

    fn set_flags(&self, handle: FsHandle, fd_flags: FdFlags) -> Result<(), FsError> {
        self.archive()?.set_flags(handle, fd_flags)
    }

    fn stat_handle(&self, handle: FsHandle) -> Result<FileStat, FsError> {
        self.archive()?.stat_handle(handle)
    }

    fn sync(&self, handle: FsHandle, data_only: bool) -> Result<(), FsError> {
        self.archive()?.sync(handle, data_only)
    }

    fn close(&self, handle: FsHandle, commit: bool) -> Result<(), FsError> {
        self.archive()?.close(handle, commit)
    }

    fn readdir_page(
        &self,
        handle: FsHandle,
        cursor: Option<&str>,
        max_entries: usize,
    ) -> Result<DirPage, FsError> {
        self.archive()?.readdir_page(handle, cursor, max_entries)
    }

    fn stat_path(&self, path: &str, follow_symlinks: bool) -> Result<FileStat, FsError> {
        self.archive()?.stat_path(path, follow_symlinks)
    }

    fn mkdir(&self, path: &str) -> Result<(), FsError> {
        self.archive()?.mkdir(path)
    }

    fn unlink(&self, path: &str) -> Result<(), FsError> {
        self.archive()?.unlink(path)
    }

    fn rmdir(&self, path: &str) -> Result<(), FsError> {
        self.archive()?.rmdir(path)
    }

    fn rename(&self, old_path: &str, new_path: &str) -> Result<(), FsError> {
        self.archive()?.rename(old_path, new_path)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use wasiverse_wasi_p1::Errno;

    #[test]
    fn an_archive_that_could_not_be_read_once_is_read_at_the_next_call() {
        let mut zip = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
        zip.start_file("a.txt", zip::write::SimpleFileOptions::default())
            .unwrap();
        zip.write_all(b"hello").unwrap();
        let bytes = zip.finish().unwrap().into_inner();
        let reads = Arc::new(Mutex::new(0));
        let counted = Arc::clone(&reads);
        let fs = LateArchive::mount(move || {
            let mut reads = counted.lock().unwrap();
            *reads += 1;
            match *reads {
                1 => Err(FsError::errno(Errno::Mfile)),
                _ => ZipFs::from_bytes_with_budget(bytes.clone(), StagedByteBudget::new(1024)),
            }
        });
        let size = || fs.stat_path("a.txt", true).map(|stat| stat.size);
        assert_eq!(size().unwrap_err().errno, Errno::Mfile);
        assert_eq!(size().unwrap(), 5);
        assert_eq!(size().unwrap(), 5);
        assert_eq!(*reads.lock().unwrap(), 2);
    }
}
