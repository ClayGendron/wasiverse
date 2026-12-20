//! Single audited platform FFI seam isolating OS-specific filesystem identity, cache security
//! checks, atomic private file creation, and process ID queries.
//!
//! All `#[cfg(unix)]` / `#[cfg(windows)]` platform branches and OS FFI `unsafe` calls in the
//! core crate are confined to this module (and the single `Module::deserialize_open_file` call
//! in `cache.rs`).

#[cfg(unix)]
mod posix;
#[cfg(windows)]
mod windows;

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
pub fn current_pid() -> u32 {
    #[cfg(unix)]
    {
        posix::current_pid()
    }
    #[cfg(windows)]
    {
        windows::current_pid()
    }
    #[cfg(not(any(unix, windows)))]
    {
        std::process::id()
    }
}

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

/// Compute the default cache directory for this user, honoring `$WASIVERSE_CACHE` if set.
pub fn default_cache_dir() -> Option<PathBuf> {
    if let Ok(val) = std::env::var("WASIVERSE_CACHE")
        && !val.is_empty()
    {
        return Some(PathBuf::from(val));
    }
    #[cfg(unix)]
    {
        posix::default_cache_dir()
    }
    #[cfg(windows)]
    {
        windows::default_cache_dir()
    }
    #[cfg(not(any(unix, windows)))]
    {
        None
    }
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
    #[cfg(unix)]
    {
        dirs.extend(posix::all_default_cache_dirs());
    }
    #[cfg(windows)]
    {
        dirs.extend(windows::all_default_cache_dirs());
    }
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
    #[cfg(unix)]
    {
        posix::default_artifacts_dir()
    }
    #[cfg(windows)]
    {
        windows::default_artifacts_dir()
    }
    #[cfg(not(any(unix, windows)))]
    {
        None
    }
}

/// Walk `path` resolving OS file identities for every existing ancestor and refusing symlinks
/// inside user-writable directories when `refuse_writable_symlinks` is true.
pub fn walk_host_path(
    path: &Path,
    refuse_writable_symlinks: bool,
    allow_missing: bool,
) -> io::Result<WalkedPath> {
    #[cfg(unix)]
    {
        posix::walk_host_path(path, refuse_writable_symlinks, allow_missing)
    }
    #[cfg(windows)]
    {
        windows::walk_host_path(path, refuse_writable_symlinks, allow_missing)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (path, refuse_writable_symlinks, allow_missing);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

/// Read the OS file identity of an existing file or directory path without following the final link.
pub fn path_identity(path: &Path) -> io::Result<FileIdentity> {
    #[cfg(unix)]
    {
        posix::path_identity(path)
    }
    #[cfg(windows)]
    {
        windows::path_identity(path)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = path;
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

/// Ensure `cache_dir` exists with guarded private ownership and permissions (mode `0700` on POSIX,
/// or root-owned `0755` when `allow_system_cache` is true) and verify every ancestor directory on
/// the way to it cannot be modified by another user.
pub fn verify_or_create_cache_dir(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<PathBuf> {
    #[cfg(unix)]
    {
        posix::verify_or_create_cache_dir(cache_dir, allow_system_cache)
    }
    #[cfg(windows)]
    {
        windows::verify_or_create_cache_dir(cache_dir, allow_system_cache)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (cache_dir, allow_system_cache);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

/// Verify an existing cache directory without creating missing directories (read-only safe).
pub fn verify_existing_cache_dir(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<PathBuf> {
    #[cfg(unix)]
    {
        posix::verify_existing_cache_dir(cache_dir, allow_system_cache)
    }
    #[cfg(windows)]
    {
        windows::verify_existing_cache_dir(cache_dir, allow_system_cache)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (cache_dir, allow_system_cache);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

/// Open a `.cwasm` file inside an already-verified cache directory without check-to-open TOCTOU,
/// verifying regular file type, `nlink == 1`, private ownership/mode, and no unexpected ACLs.
pub fn open_verified_cache_file(
    cache_dir: &Path,
    file_name: &str,
    allow_system_cache: bool,
) -> io::Result<File> {
    #[cfg(unix)]
    {
        posix::open_verified_cache_file(cache_dir, file_name, allow_system_cache)
    }
    #[cfg(windows)]
    {
        windows::open_verified_cache_file(cache_dir, file_name, allow_system_cache)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (cache_dir, file_name, allow_system_cache);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

/// A stamp of the file `file` is open on, which changes when the file is replaced or written
/// again: the file's own identity, its size, and the time of its last write. On POSIX the
/// identity is its inode. On Windows it is its volume's serial number, its index on that volume,
/// and the time it was made, since a copy there keeps the size and the time of the last write. A
/// copy of the file elsewhere, or another file renamed into its place, has another stamp, and a
/// record written with an older shape of stamp matches no file.
pub fn file_stamp(file: &File) -> io::Result<String> {
    let meta = file.metadata()?;
    let written = meta
        .modified()?
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_nanos());
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        Ok(format!("{}:{}:{written}", meta.ino(), meta.len()))
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        let id = windows::handle_identity(file)?;
        let made = meta.creation_time();
        Ok(format!(
            "{:x}-{:x}-{made}:{}:{written}",
            id.device,
            id.inode,
            meta.len()
        ))
    }
    #[cfg(not(any(unix, windows)))]
    {
        Ok(format!("{}:{written}", meta.len()))
    }
}

/// Atomically write `bytes` into `cache_dir / file_name` with restrictive permissions (`0600`, or
/// `0644` for system caches), calling `sync_all` before rename so active `MAP_PRIVATE` readers
/// never observe `SIGBUS` or partial contents.
pub fn write_atomic_cache_file(
    cache_dir: &Path,
    file_name: &str,
    bytes: &[u8],
    allow_system_cache: bool,
) -> io::Result<()> {
    #[cfg(unix)]
    {
        posix::write_atomic_cache_file(cache_dir, file_name, bytes, allow_system_cache)
    }
    #[cfg(windows)]
    {
        windows::write_atomic_cache_file(cache_dir, file_name, bytes, allow_system_cache)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (cache_dir, file_name, bytes, allow_system_cache);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

/// Make the empty file `file_name` in the cache folder `cache_dir` when no file there has that
/// name, with the mode and owner the folder's other files are made with. Whatever is already at
/// that name, a link included, is left as it is and never followed. Open the file with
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
        options.mode(posix::cache_file_mode(allow_system_cache));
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
pub fn open_verified_private_file(path: &Path) -> io::Result<File> {
    #[cfg(unix)]
    {
        posix::open_verified_private_file(path)
    }
    #[cfg(windows)]
    {
        windows::open_verified_private_file(path)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = path;
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

/// Atomically write a private file (`0600` on POSIX) into an existing or newly created user
/// directory without requiring the parent directory itself to be `0700`.
pub fn write_atomic_private_file(path: &Path, bytes: &[u8]) -> io::Result<()> {
    #[cfg(unix)]
    {
        posix::write_atomic_private_file(path, bytes)
    }
    #[cfg(windows)]
    {
        windows::write_atomic_private_file(path, bytes)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (path, bytes);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "unsupported host platform",
        ))
    }
}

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
pub fn make_private_dirs(
    existing: &Path,
    existing_id: FileIdentity,
    missing: &[String],
) -> io::Result<FileIdentity> {
    #[cfg(unix)]
    {
        posix::make_private_dirs(existing, existing_id, missing)
    }
    #[cfg(windows)]
    {
        windows::make_private_dirs(existing, existing_id, missing)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (existing, existing_id, missing);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "folders cannot be made safely here",
        ))
    }
}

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
/// lock in `folder` can be trusted, so nothing there may be removed on a lock's word.
pub fn lock_mark(folder: &Path) -> Option<String> {
    #[cfg(unix)]
    {
        if !posix::keeps_locks(folder) {
            return None;
        }
        posix::boot_id()
    }
    #[cfg(windows)]
    {
        windows::on_fixed_drive(folder).then(String::new)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = folder;
        None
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

/// Read all bytes of a caller-supplied file via [`open_readonly_file`].
pub fn read_file_bytes(path: &Path) -> io::Result<Vec<u8>> {
    use std::io::Read;
    let mut file = open_readonly_file(path)?;
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)?;
    Ok(bytes)
}

#[cfg(unix)]
pub use posix::OwnPrivateDir;
#[cfg(windows)]
pub use windows::OwnPrivateDir;

/// Take the lock of the lock file `name` in `folder` when no process holds it and it can be
/// trusted: a plain file of this user's, not a link, that carries `mark`. `None` when the lock
/// is held, when its state cannot be read, or when the file is not one this user's lock would
/// be.
#[cfg(any(unix, windows))]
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
        assert!(lock_mark(&std::env::temp_dir()).is_some_and(|m| !m.is_empty()));
        // A filesystem the kernel makes up, which keeps no lock a sweep could trust.
        #[cfg(target_vendor = "apple")]
        let other = Path::new("/dev");
        #[cfg(target_os = "linux")]
        let other = Path::new("/proc");
        assert_eq!(lock_mark(other), None);
    }
}
