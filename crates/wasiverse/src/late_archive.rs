//! A program's library archive, mounted unread.

use std::sync::{Arc, LazyLock};

use wasiverse_wasi_p1::{
    AccessMode, DirPage, FdFlags, FileStat, FsError, FsHandle, HandleFs, OpenFlags, OpenedHandle,
    WriteTarget, ZipFs,
};

type ReadArchive = Box<dyn FnOnce() -> Result<ZipFs, FsError> + Send>;

/// An archive that is read when the program first asks for a file in it. Reading one takes longer
/// than most small programs run, and most of them open no file in it. An archive that cannot be
/// read fails each file call with that failure.
pub(crate) struct LateArchive(LazyLock<Result<ZipFs, FsError>, ReadArchive>);

impl LateArchive {
    pub(crate) fn mount(
        read: impl FnOnce() -> Result<ZipFs, FsError> + Send + 'static,
    ) -> Arc<dyn HandleFs> {
        Arc::new(Self(LazyLock::new(Box::new(read))))
    }

    fn archive(&self) -> Result<&ZipFs, FsError> {
        self.0.as_ref().map_err(Clone::clone)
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
