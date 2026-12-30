//! Single audited platform FFI seam isolating OS-specific filesystem identity, cache security
//! checks, atomic private file creation, and process ID queries.
//!
//! All `#[cfg(unix)]` / `#[cfg(windows)]` platform branches and OS FFI `unsafe` calls in the
//! core crate are confined to this module, but for two calls that say why they are sound: the
//! `Module::deserialize_open_file` in `cache.rs`, and the `lay_file_over` in
//! `snapshot_memory.rs`.

#[cfg(unix)]
mod posix;
#[cfg(windows)]
mod windows;

#[cfg(unix)]
use posix as os;
#[cfg(windows)]
use windows as os;

use std::fs::File;
use std::io;
use std::path::{Path, PathBuf};

/// Platform-independent file identity (`(dev, ino)` on POSIX; `(volume_serial, file_index)` on Windows).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct FileIdentity {
    pub device: u64,
    pub inode: u64,
}

/// Result of walking a host directory from its root without following untrusted symlinks.
#[derive(Debug, Clone)]
pub struct WalkedPath {
    /// Canonical resolved path of the deepest existing ancestor.
    pub existing_path: PathBuf,
    /// Chain of file identities from the deepest existing ancestor up to the filesystem root.
    pub chain: Vec<FileIdentity>,
    /// Any trailing missing path components beyond `existing_path` (only when `allow_missing` is true).
    pub missing: Vec<String>,
}

/// Current operating system process identifier (used for lock-free post-engine fork detection).
pub use os::current_pid;

/// A signal's handler as an address, with whether it is handed each fault's details, or `None`
/// when it cannot be read.
pub type TrapHandler = Option<(usize, bool)>;

/// Each signal Wasmtime catches a program's faults with, by name, and the process's handler for
/// it now, with whether it is handed each fault's details. Windows has none: there Wasmtime catches
/// faults with a vectored exception handler, which a handler added later does not replace.
pub fn trap_signal_handlers() -> Vec<(&'static str, TrapHandler)> {
    #[cfg(unix)]
    {
        posix::trap_signals()
            .into_iter()
            .map(|(signum, name)| (name, posix::signal_handler(signum)))
            .collect()
    }
    #[cfg(not(unix))]
    {
        Vec::new()
    }
}

/// Whether `e` says that this process, or the system, has as many files open as it may, which
/// passes once some are closed.
pub fn is_out_of_files(e: &io::Error) -> bool {
    #[cfg(unix)]
    const CODES: [i32; 2] = [libc::EMFILE, libc::ENFILE];
    // ERROR_TOO_MANY_OPEN_FILES.
    #[cfg(not(unix))]
    const CODES: [i32; 1] = [4];
    e.get_ref().is_some_and(|told| told.is::<OutOfFiles>())
        || e.raw_os_error().is_some_and(|code| CODES.contains(&code))
}

/// What could not be done for want of an open file.
#[derive(Debug, thiserror::Error)]
#[error("{0}: this process has as many files open as it may")]
struct OutOfFiles(String);

/// The error for `what`, which could not be done for want of an open file.
pub fn out_of_files(what: impl std::fmt::Display) -> io::Error {
    io::Error::other(OutOfFiles(what.to_string()))
}

/// How many files this process may have open, on a system where a module compiled in memory holds
/// one open.
pub(crate) fn most_open_files() -> Option<u64> {
    #[cfg(any(target_os = "linux", target_os = "android"))]
    {
        posix::most_open_files()
    }
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    {
        None
    }
}

/// Stacks for programs that are cleared and used again, and not mapped for each run and unmapped
/// after it. Both change what this process has mapped, for which its other threads wait. The top
/// `kept` bytes of a stack stay in memory. The answer is `None` where the system counts every
/// page a process may write, since a stack is 16 MiB of such pages of which little is ever used.
#[cfg(target_os = "linux")]
pub(crate) fn used_again_stacks(kept: usize) -> Option<std::sync::Arc<dyn wasmtime::StackCreator>> {
    posix::used_again_stacks(kept)
}

#[cfg(target_os = "linux")]
pub(crate) use posix::SealedMemory;

/// Bytes in a file in memory that nothing can change, which only Linux has.
#[cfg(not(target_os = "linux"))]
#[derive(Debug)]
pub(crate) enum SealedMemory {}

#[cfg(not(target_os = "linux"))]
impl SealedMemory {
    pub(crate) fn of(_: &[u8]) -> io::Result<Self> {
        Err(io::ErrorKind::Unsupported.into())
    }

    pub(crate) fn file(&self) -> &File {
        match *self {}
    }
}

#[cfg(not(target_os = "linux"))]
impl std::ops::Deref for SealedMemory {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        match *self {}
    }
}

/// Lay `file`, that of a [`SealedMemory`] as long as `pages`, over `pages`, which then read as
/// the file does. A write to one copies that page and changes no other mapping of the file. The
/// answer is false when the system would not map it, and then `pages` read as zeros or as they did.
///
/// # Safety
/// - `pages` are private pages of this process that can be read and written, and whoever made them
///   gives them back to the system and never uses them again as the pages they were.
/// - After an error `pages` may be gone, and nothing may read or write them.
#[allow(unsafe_code)]
pub(crate) unsafe fn lay_file_over(pages: &mut [u8], file: &File) -> io::Result<bool> {
    #[cfg(target_os = "linux")]
    {
        // SAFETY: the caller keeps the same promises.
        unsafe { posix::lay_file_over(pages, file) }
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (pages, file);
        Ok(false)
    }
}

/// Copy `pages` now, where they are still shared with their file, and not each at its first write.
/// They read as before. Only Linux is asked for this, and it may refuse.
pub(crate) fn copy_pages_ahead(pages: &mut [u8]) -> io::Result<()> {
    #[cfg(target_os = "linux")]
    {
        posix::copy_pages_ahead(pages)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = pages;
        Err(io::ErrorKind::Unsupported.into())
    }
}

/// Call `each` with the number, from 0 on, of every page of `memory` that is this process's own
/// copy, as a page of a private mapping is once it was written. The answer is the size of a page.
/// Only Linux tells.
pub(crate) fn written_pages(memory: &[u8], each: impl FnMut(usize)) -> io::Result<usize> {
    #[cfg(target_os = "linux")]
    {
        posix::written_pages(memory, each)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (memory, each);
        Err(io::ErrorKind::Unsupported.into())
    }
}

/// Compute the default cache directory for this user, honoring `$WASIVERSE_CACHE` if set.
pub fn default_cache_dir() -> Option<PathBuf> {
    if let Ok(val) = std::env::var("WASIVERSE_CACHE")
        && !val.is_empty()
    {
        return Some(PathBuf::from(val));
    }
    os::default_cache_dir()
}

/// Return the default system-wide shared cache directory (`/usr/local/share/wasiverse/cache` on
/// Unix, `%ProgramData%\wasiverse\cache` on Windows).
pub fn default_system_cache_dir() -> PathBuf {
    #[cfg(windows)]
    {
        let base = std::env::var("ProgramData").unwrap_or_else(|_| r"C:\ProgramData".to_string());
        PathBuf::from(base).join("wasiverse").join("cache")
    }
    #[cfg(not(windows))]
    {
        PathBuf::from("/usr/local/share/wasiverse/cache")
    }
}

/// Return EVERY cache directory computable by any process running as this user (including
/// `$WASIVERSE_CACHE`, `$XDG_CACHE_HOME`, `$HOME` defaults, and passwd-database homes).
pub fn all_computable_cache_dirs(explicit_cache: Option<&Path>) -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    if let Some(p) = explicit_cache {
        dirs.push(p.to_path_buf());
    }
    if let Ok(val) = std::env::var("WASIVERSE_CACHE")
        && !val.is_empty()
    {
        dirs.push(PathBuf::from(val));
    }
    dirs.extend(os::all_default_cache_dirs());
    dirs.push(default_system_cache_dir());
    let mut dedup = Vec::new();
    for d in dirs {
        if !dedup.contains(&d) {
            dedup.push(d);
        }
    }
    dedup
}

/// Default persistent artifact directory (`$WASIVERSE_STORE`, `$XDG_DATA_HOME`, etc.).
pub fn default_artifacts_dir() -> Option<PathBuf> {
    if let Ok(val) = std::env::var("WASIVERSE_STORE")
        && !val.is_empty()
    {
        return Some(PathBuf::from(val));
    }
    os::default_artifacts_dir()
}

/// Walk `path` resolving OS file identities for every existing ancestor and refusing symlinks
/// inside user-writable directories when `refuse_writable_symlinks` is true.
pub use os::walk_host_path;

/// Read the OS file identity of an existing file or directory path without following the final link.
pub use os::path_identity;

/// Ensure `cache_dir` exists with guarded private ownership and permissions (mode `0700` on POSIX,
/// or root-owned `0755` when `allow_system_cache` is true) and verify every ancestor directory on
/// the way to it cannot be modified by another user.
pub use os::verify_or_create_cache_dir;

/// Verify an existing cache directory without creating missing directories (read-only safe).
pub use os::verify_existing_cache_dir;

/// Open a `.cwasm` file inside an already-verified cache directory without check-to-open TOCTOU,
/// verifying regular file type, `nlink == 1`, private ownership/mode, and no unexpected ACLs.
pub use os::open_verified_cache_file;

/// A stamp of the file `file` is open on, which changes when the file is replaced or written
/// again: the file's own identity, its size, the time of its last write, and the time of its last
/// change of any kind, with a colon between them. On POSIX the identity is its inode. On Windows
/// it is its volume's serial number, its index on that volume, and the time it was made, since a
/// copy there keeps the size and the time of the last write. A copy of the file elsewhere, or
/// another file renamed into its place, has another identity.
///
/// A program may set the time of a file's last write to any time it likes. The system alone sets
/// the time of its last change, at each write and at each change of its name, its owner, its
/// mode, or its times, so a file changed where it is has another stamp whatever else was put
/// back. Where Windows cannot give that time, as on some network shares, a dash stands for it.
pub fn file_stamp(file: &File) -> io::Result<String> {
    let meta = file.metadata()?;
    let written = meta
        .modified()?
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_nanos());
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        // The seconds and the nanoseconds stand apart, so a time before 1970 is no special case.
        Ok(format!(
            "{}:{}:{written}:{}.{}",
            meta.ino(),
            meta.len(),
            meta.ctime(),
            meta.ctime_nsec()
        ))
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        let id = windows::handle_identity(file)?;
        let made = meta.creation_time();
        let changed = windows::change_time(file).map_or("-".to_string(), |t| t.to_string());
        Ok(format!(
            "{:x}-{:x}-{made}:{}:{written}:{changed}",
            id.device,
            id.inode,
            meta.len()
        ))
    }
}

/// Atomically write `bytes` into `cache_dir / file_name` with restrictive permissions (`0600`, or
/// `0644` for system caches), calling `sync_all` before rename so active `MAP_PRIVATE` readers
/// never observe `SIGBUS` or partial contents.
pub use os::write_atomic_cache_file;

/// Make the empty file `file_name` in the cache folder `cache_dir` when no file there has that
/// name. On Unix it is for this user alone, in a system cache too, whose other files every user
/// may read: whoever may open a lock file may hold its lock. Whatever is already at that name, a
/// link included, is left as it is and never followed. Open the file with
/// [`open_verified_cache_file`], which checks it as it checks every other file of the cache.
pub fn create_cache_file_if_absent(
    cache_dir: &Path,
    file_name: &str,
    allow_system_cache: bool,
) -> io::Result<()> {
    if file_name.is_empty() || file_name.contains(['/', '\\', '\0']) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid cache filename",
        ));
    }
    let dir = verify_existing_cache_dir(cache_dir, allow_system_cache)?;
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
        options.custom_flags(posix::create_open_flags());
    }
    match options.open(dir.join(file_name)) {
        Ok(_) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        Err(e) => Err(e),
    }
}

/// Verify a saved snapshot file is owned by the current user, regular, single-link, and not
/// writable by group/others, without creating nonexistent parent directories or rejecting
/// ordinary `0755` parent directories.
pub use os::open_verified_private_file;

/// Atomically write a private file (`0600` on POSIX) into an existing or newly created user
/// directory without requiring the parent directory itself to be `0700`.
pub use os::write_atomic_private_file;

/// Create one new folder that only the current user may read, write or enter (`0700` on POSIX;
/// on Windows a folder under the user's own temporary folder inherits its owner-only access).
/// An existing folder at `path` is an error.
pub fn create_private_dir(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().mode(0o700).create(path)
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir(path)
    }
}

/// Make the folders `missing` names, one inside the next, in `existing`, the folder whose
/// identity is `existing_id`, each for this user alone on Unix. An entry already there is taken
/// only if it is a folder this user could have made for the same purpose; a link, a file, or a
/// folder of anyone else's is refused. Returns the identity of the last folder.
pub use os::make_private_dirs;

/// Remove the empty folder at `path`, waiting a little on Windows for another process that
/// holds it for a moment to let it go.
pub fn remove_empty_dir(path: &Path) -> io::Result<()> {
    #[cfg(windows)]
    {
        windows::remove_empty_dir(path)
    }
    #[cfg(not(windows))]
    {
        std::fs::remove_dir(path)
    }
}

/// The name `path`'s last part has on the disk, which may differ from how `path` spells it, as a
/// Windows short name does. `None` when it cannot be read.
pub fn real_name(path: &Path) -> Option<String> {
    #[cfg(windows)]
    {
        windows::real_name(path)
    }
    #[cfg(not(windows))]
    {
        path.file_name().map(|n| n.to_string_lossy().into_owned())
    }
}

/// `path` with every link on the way resolved, where the walk would keep one as it is: a
/// junction or other reparse point on Windows. Elsewhere the walk resolves links itself, and
/// this is `None`.
pub fn real_path(path: &Path) -> Option<PathBuf> {
    #[cfg(windows)]
    {
        windows::real_path(path)
    }
    #[cfg(not(windows))]
    {
        let _ = path;
        None
    }
}

/// The mark a lock file in `folder` carries, so that a later reader can tell whether it would see
/// the lock held. A lock is trusted only on a filesystem this machine keeps itself, and known to
/// keep locks: one shared between machines may keep each machine's locks apart, and one served
/// by a program may answer that a lock was taken without keeping it. On Linux and macOS the mark
/// is this boot of this kernel, so a lock is trusted only by a process under the same kernel. On
/// Windows the mark is empty when `folder` is on a fixed drive of this machine. `None` means no
/// lock in `folder` can be trusted, so nothing there may be removed on a lock's word. An error
/// means that no file is free to find out with.
pub fn lock_mark(folder: &Path) -> io::Result<Option<String>> {
    #[cfg(unix)]
    {
        if !posix::keeps_locks(folder) {
            return Ok(None);
        }
        posix::boot_id()
    }
    #[cfg(windows)]
    {
        Ok(windows::on_fixed_drive(folder).then(String::new))
    }
}

/// Make a new lock file at `path` that holds `mark`, for this user alone, and take its lock.
/// The lock is held while the returned file is open. The kernel lets it go when the process
/// ends, however it ends. On a failure no file is left at `path`.
pub fn create_held_lock(path: &Path, mark: &str) -> io::Result<File> {
    use std::io::Write;
    let mut options = std::fs::OpenOptions::new();
    options.read(true).write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
        options.custom_flags(posix::create_open_flags());
    }
    let mut file = options.open(path)?;
    let held = match file.try_lock() {
        Ok(()) => file.write_all(mark.as_bytes()),
        Err(std::fs::TryLockError::WouldBlock) => Err(io::Error::from(io::ErrorKind::WouldBlock)),
        Err(std::fs::TryLockError::Error(e)) => Err(e),
    };
    if let Err(e) = held {
        drop(file);
        let _ = std::fs::remove_file(path);
        return Err(e);
    }
    Ok(file)
}

/// Open a caller-supplied file read-only, setting `O_NOCTTY` on Unix so a terminal device cannot
/// become the controlling terminal.
pub fn open_readonly_file(path: &Path) -> io::Result<File> {
    #[cfg(unix)]
    {
        posix::open_readonly_file(path)
    }
    #[cfg(not(unix))]
    {
        File::open(path)
    }
}

/// Read a caller-supplied file of text via [`open_readonly_file`].
pub fn read_file_text(path: &Path) -> io::Result<String> {
    use std::io::Read;
    let mut text = String::new();
    open_readonly_file(path)?.read_to_string(&mut text)?;
    Ok(text)
}

/// Read all bytes of a caller-supplied file via [`open_readonly_file`].
pub fn read_file_bytes(path: &Path) -> io::Result<Vec<u8>> {
    use std::io::Read;
    let mut file = open_readonly_file(path)?;
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)?;
    Ok(bytes)
}

pub use os::OwnPrivateDir;

/// Take the lock of the lock file `name` in `folder` when no process holds it and it can be
/// trusted: a plain file of this user's, not a link, that carries `mark`. `None` when the lock
/// is held, when its state cannot be read, or when the file is not one this user's lock would
/// be.
pub fn take_free_lock(folder: &OwnPrivateDir, name: &str, mark: &str) -> Option<File> {
    use std::io::Read;
    let mut file = folder.open_lock(name).ok()?;
    file.try_lock().ok()?;
    let mut text = String::new();
    file.read_to_string(&mut text).ok()?;
    (text == mark).then_some(file)
}

#[cfg(all(test, any(target_os = "linux", target_vendor = "apple")))]
mod lock_mark_tests {
    use super::lock_mark;
    use std::path::Path;

    #[test]
    fn a_lock_is_trusted_on_the_local_temporary_folder_and_on_no_other_kind_of_filesystem() {
        assert!(
            lock_mark(&std::env::temp_dir())
                .unwrap()
                .is_some_and(|m| !m.is_empty())
        );
        // A filesystem the kernel makes up, which keeps no lock a sweep could trust.
        #[cfg(target_vendor = "apple")]
        let other = Path::new("/dev");
        #[cfg(target_os = "linux")]
        let other = Path::new("/proc");
        assert_eq!(lock_mark(other).unwrap(), None);
    }
}
