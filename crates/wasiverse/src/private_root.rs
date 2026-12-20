#![forbid(unsafe_code)]
//! The private folder a run or a session is given as its `/` with `root: Some(Root::Private)`,
//! and the sweep that removes the ones a killed process left behind.
//!
//! Each private root lives in a folder of its own in the system's temporary folder:
//!
//! ```text
//! wasiverse-root-<process>-<random>-<attempt>/   for this user alone
//!     lock                                       locked for as long as the root is in use
//!     root/                                      the program's `/`
//! ```
//!
//! The lock is an operating system lock on an open file. The kernel lets it go when the process
//! ends, however it ends, so a lock that can be taken proves that no process uses the root. A
//! process id cannot prove that, since processes in two containers may share a temporary folder
//! and the same ids. The lock file sits beside the program's `/`, where the program cannot reach
//! it. It is locked before `root/` is made, so a folder whose `root/` is there has been locked.

use crate::Error;
use crate::options::invalid;
use std::fs::File;
use std::path::{Path, PathBuf};
use wasiverse_core::grants::PrivateRoots;
use wasiverse_core::platform::{
    create_held_lock, create_private_dir, is_own_private_dir, lock_mark, take_free_lock,
};

/// The start of every private root's folder name.
const NAME_PREFIX: &str = "wasiverse-root-";
/// The lock file's name in a root's folder.
const LOCK: &str = "lock";
/// The program's `/` in a root's folder.
const ROOT: &str = "root";

/// The most entries of the temporary folder one sweep reads, so a huge folder cannot stall a call.
const SWEEP_READS: usize = 65_536;
/// The most left-looking roots one sweep tries to lock.
const SWEEP_TRIES: usize = 16;
/// The most left roots one sweep removes, so the cost of removing them is spread across calls.
const SWEEP_REMOVES: usize = 2;

/// A private folder made for one run or session as its `/`, removed when it is dropped.
pub(crate) struct Scratch {
    /// The root's own folder in the temporary folder, which holds the lock and the root.
    folder: PathBuf,
    /// The program's `/`.
    path: PathBuf,
    /// The open lock file, held for as long as the root is in use. `None` where no lock can be
    /// trusted: such a root is never swept, and a killed process leaves it.
    lock: Option<File>,
    /// The process that made the folder.
    made_in: u32,
}

impl Scratch {
    /// The folder the program sees as `/`.
    pub(crate) fn path(&self) -> &Path {
        &self.path
    }

    /// Where private roots are made: the system's temporary folder, under names that start
    /// with [`NAME_PREFIX`]. `own` is the root of the call being judged, if it has one.
    pub(crate) fn place(own: Option<&Scratch>) -> PrivateRoots {
        PrivateRoots {
            folder: std::env::temp_dir(),
            name_prefix: NAME_PREFIX.to_string(),
            own: own.map(|s| s.path.clone()),
        }
    }

    /// Make a private root in the temporary folder, then sweep the roots killed processes left
    /// there.
    pub(crate) fn new() -> Result<Self, Error> {
        let temp = Self::place(None).folder;
        let mark = lock_mark(&temp);
        let scratch = Self::new_in(&temp, mark.as_deref())?;
        if let Some(mark) = &mark {
            sweep(&temp, mark);
        }
        Ok(scratch)
    }

    /// Make a private root in `temp`, locked with `mark` when there is one.
    fn new_in(temp: &Path, mark: Option<&str>) -> Result<Self, Error> {
        let mut attempt = 0u32;
        let folder = loop {
            let folder = temp.join(folder_name(attempt));
            match create_private_dir(&folder) {
                Ok(()) => break folder,
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && attempt < 8 => {
                    attempt += 1;
                }
                Err(e) => return Err(invalid(format!("root: {}: {e}", folder.display()))),
            }
        };
        // A root whose lock cannot be taken is still made. It has no lock file, so no sweep
        // ever removes it.
        let lock = mark.and_then(|mark| create_held_lock(&folder.join(LOCK), mark).ok());
        let scratch = Self {
            path: folder.join(ROOT),
            folder,
            lock,
            made_in: std::process::id(),
        };
        let inner = |e: std::io::Error| invalid(format!("root: {e}"));
        create_private_dir(&scratch.path).map_err(inner)?;
        std::fs::create_dir_all(scratch.path.join("usr").join("local").join("lib"))
            .map_err(inner)?;
        std::fs::create_dir_all(scratch.path.join("tmp")).map_err(inner)?;
        Ok(scratch)
    }
}

/// A folder name no other run is using: the process, 64 random bits from a freshly keyed hasher,
/// and the attempt.
fn folder_name(attempt: u32) -> String {
    use std::hash::BuildHasher;
    let random = std::collections::hash_map::RandomState::new().hash_one(attempt);
    format!(
        "{NAME_PREFIX}{}-{random:016x}-{attempt}",
        std::process::id()
    )
}

/// Whether `name` is a name [`folder_name`] gives.
fn is_folder_name(name: &str) -> bool {
    let Some(rest) = name.strip_prefix(NAME_PREFIX) else {
        return false;
    };
    let parts: Vec<&str> = rest.split('-').collect();
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    matches!(parts.as_slice(), [pid, random, attempt]
        if digits(pid)
            && random.len() == 16
            && random.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            && digits(attempt))
}

impl Drop for Scratch {
    /// The folder is removed by the process that made it. A forked copy leaves it: the folder
    /// is its parent's and may still be in use there. The root goes first, while the lock is
    /// held, so no sweep starts on it; the lock and the folder go after the lock is let go. What
    /// cannot be removed, such as a folder the host made read-only, is left without a lock file.
    fn drop(&mut self) {
        if std::process::id() != self.made_in {
            return;
        }
        let _ = std::fs::remove_dir_all(&self.path);
        if self.lock.take().is_some() {
            let _ = std::fs::remove_file(self.folder.join(LOCK));
        }
        let _ = std::fs::remove_dir(&self.folder);
    }
}

/// Remove some of the private roots in `temp` that no process uses any more. A root is removed
/// only when all of these hold: its folder has a private root's name, is a real folder of this
/// user's that no one else may open, and holds a `root/` folder that is not a link; and its lock
/// file is a plain file of this user's, carries `mark`, and its lock can be taken. Anything
/// else is left as it is, which is the safe side. Errors leave the folder too.
fn sweep(temp: &Path, mark: &str) -> usize {
    let Ok(entries) = std::fs::read_dir(temp) else {
        return 0;
    };
    let mut names: Vec<String> = entries
        .take(SWEEP_READS)
        .filter_map(|entry| entry.ok()?.file_name().into_string().ok())
        .filter(|name| is_folder_name(name))
        .collect();
    // A random order, so that roots still in use cannot hide the left ones behind them.
    let order = std::collections::hash_map::RandomState::new();
    names.sort_by_cached_key(|name| std::hash::BuildHasher::hash_one(&order, name));
    let mut removed = 0;
    for name in names.iter().take(SWEEP_TRIES) {
        if removed == SWEEP_REMOVES {
            break;
        }
        if remove_if_left(&temp.join(name), mark) {
            removed += 1;
        }
    }
    removed
}

/// Remove the private root in `folder` if no process uses it. Returns whether it was removed.
fn remove_if_left(folder: &Path, mark: &str) -> bool {
    let root = folder.join(ROOT);
    let is_real_dir =
        |path: &Path| std::fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_dir());
    // A folder without `root/` may be one being made, whose lock is not yet taken.
    if !is_own_private_dir(folder) || !is_real_dir(&root) {
        return false;
    }
    let Some(lock) = take_free_lock(&folder.join(LOCK), mark) else {
        return false;
    };
    // Its maker may have removed `root/` and let the lock go a moment ago. It then removes
    // the rest itself.
    if !is_real_dir(&root) {
        return false;
    }
    let removed = std::fs::remove_dir_all(&root).is_ok();
    // A root that cannot be removed whole, as when it holds a folder the host made read-only,
    // loses its lock file all the same, as it does at the end of its own call, so that no later
    // sweep pays for it again.
    drop(lock);
    let _ = std::fs::remove_file(folder.join(LOCK));
    let _ = std::fs::remove_dir(folder);
    removed
}

#[cfg(test)]
mod tests {
    use super::{LOCK, ROOT, Scratch, is_folder_name, sweep};
    use std::path::{Path, PathBuf};

    const MARK: &str = "this boot";

    /// Make a root in `temp` as a process does, then leave it as a killed process would: its
    /// files stay, and its lock is let go.
    fn left_root(temp: &Path) -> PathBuf {
        let mut scratch = Scratch::new_in(temp, Some(MARK)).expect("a private root");
        std::fs::write(
            scratch.path().join("tmp").join("work"),
            b"what the program wrote",
        )
        .expect("a file");
        scratch.made_in = scratch.made_in.wrapping_add(1);
        let folder = scratch.folder.clone();
        drop(scratch);
        assert!(folder.join(ROOT).join("tmp").join("work").is_file());
        folder
    }

    fn roots_in(temp: &Path) -> Vec<String> {
        let mut names: Vec<String> = std::fs::read_dir(temp)
            .expect("the folder")
            .map(|e| {
                e.expect("an entry")
                    .file_name()
                    .into_string()
                    .expect("a name")
            })
            .collect();
        names.sort();
        names
    }

    #[test]
    fn a_root_has_its_lock_beside_the_programs_slash() {
        let temp = tempfile::tempdir().expect("a folder");
        let scratch = Scratch::new_in(temp.path(), Some(MARK)).expect("a private root");
        assert_eq!(scratch.path(), scratch.folder.join(ROOT));
        assert!(scratch.folder.join(LOCK).is_file());
        assert!(scratch.path().join("tmp").is_dir());
        assert!(
            scratch
                .path()
                .join("usr")
                .join("local")
                .join("lib")
                .is_dir()
        );
        #[cfg(unix)]
        for folder in [&scratch.folder, &scratch.path] {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(folder)
                .expect("there")
                .permissions()
                .mode();
            assert_eq!(mode & 0o777, 0o700, "{}", folder.display());
        }
        drop(scratch);
        assert_eq!(roots_in(temp.path()), Vec::<String>::new());
    }

    #[test]
    fn a_root_where_no_lock_is_trusted_has_no_lock_file_and_is_never_swept() {
        let temp = tempfile::tempdir().expect("a folder");
        let mut scratch = Scratch::new_in(temp.path(), None).expect("a private root");
        assert!(scratch.lock.is_none());
        assert!(!scratch.folder.join(LOCK).exists());
        scratch.made_in = scratch.made_in.wrapping_add(1);
        drop(scratch);
        let left = roots_in(temp.path());
        assert_eq!(sweep(temp.path(), MARK), 0);
        assert_eq!(roots_in(temp.path()), left);
    }

    #[test]
    fn a_left_root_is_swept_and_one_in_use_is_not() {
        let temp = tempfile::tempdir().expect("a folder");
        let left = left_root(temp.path());
        let live = Scratch::new_in(temp.path(), Some(MARK)).expect("a private root");
        std::fs::write(live.path().join("tmp").join("work"), b"in use").expect("a file");
        assert_eq!(sweep(temp.path(), MARK), 1);
        assert!(!left.exists(), "the left root was kept");
        assert_eq!(
            std::fs::read(live.path().join("tmp").join("work")).expect("kept"),
            b"in use"
        );
        assert_eq!(sweep(temp.path(), MARK), 0);
        drop(live);
        assert_eq!(roots_in(temp.path()), Vec::<String>::new());
    }

    #[test]
    fn a_sweep_removes_at_most_two_left_roots() {
        let temp = tempfile::tempdir().expect("a folder");
        for _ in 0..3 {
            left_root(temp.path());
        }
        assert_eq!(sweep(temp.path(), MARK), 2);
        assert_eq!(roots_in(temp.path()).len(), 1);
        assert_eq!(sweep(temp.path(), MARK), 1);
        assert_eq!(roots_in(temp.path()), Vec::<String>::new());
    }

    #[test]
    fn a_folder_that_only_looks_like_a_left_root_is_left_as_it_is() {
        let temp = tempfile::tempdir().expect("a folder");
        // No lock file.
        let no_lock = left_root(temp.path());
        std::fs::remove_file(no_lock.join(LOCK)).expect("removed");
        // A lock made under another boot, or on another machine.
        let other_boot = left_root(temp.path());
        std::fs::write(other_boot.join(LOCK), b"another boot").expect("written");
        // No `root/` folder, as when its maker is between its lock and its root.
        let no_root = left_root(temp.path());
        std::fs::remove_dir_all(no_root.join(ROOT)).expect("removed");
        // A name no root is given.
        let named = left_root(temp.path());
        std::fs::rename(&named, temp.path().join("wasiverse-root-1-2-3")).expect("renamed");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            // A folder others may open.
            let open = left_root(temp.path());
            std::fs::set_permissions(&open, std::fs::Permissions::from_mode(0o755))
                .expect("opened");
            // `root/` as a link.
            let linked = left_root(temp.path());
            std::fs::rename(linked.join(ROOT), linked.join("real")).expect("moved");
            std::os::unix::fs::symlink("real", linked.join(ROOT)).expect("a link");
            // A lock file that is a link to a free lock.
            let lock_link = left_root(temp.path());
            let free = left_root(temp.path());
            let real_lock = temp.path().join("free-lock");
            std::fs::rename(free.join(LOCK), &real_lock).expect("moved");
            std::fs::remove_dir_all(&free).expect("removed");
            std::fs::remove_file(lock_link.join(LOCK)).expect("removed");
            std::os::unix::fs::symlink(&real_lock, lock_link.join(LOCK)).expect("a link");
            // A link with a root's name to a left root elsewhere.
            let elsewhere = tempfile::tempdir().expect("a folder");
            let target = left_root(elsewhere.path());
            let name = target.file_name().expect("a name").to_owned();
            std::os::unix::fs::symlink(&target, temp.path().join(&name)).expect("a link");
            assert_eq!(sweep(temp.path(), MARK), 0);
            assert!(target.join(ROOT).is_dir(), "a sweep followed a link");
        }
        let before = roots_in(temp.path());
        assert_eq!(sweep(temp.path(), MARK), 0);
        assert_eq!(roots_in(temp.path()), before);
        assert!(no_lock.join(ROOT).is_dir() && other_boot.join(ROOT).is_dir());
    }

    #[test]
    fn a_root_is_removed_where_it_was_made_and_kept_in_any_other_process() {
        let temp = tempfile::tempdir().expect("a folder");
        let own = Scratch::new_in(temp.path(), Some(MARK)).expect("a private root");
        let folder = own.folder.clone();
        drop(own);
        assert!(!folder.exists(), "the root outlived its owner");

        // A forked copy shares its parent's open lock, so the root stays locked while either
        // lives. The copy is dropped first here, while the parent still holds the lock.
        let mut inherited = Scratch::new_in(temp.path(), Some(MARK)).expect("a private root");
        let parents = inherited
            .lock
            .as_ref()
            .expect("a lock")
            .try_clone()
            .expect("a copy");
        let folder = inherited.folder.clone();
        inherited.made_in = inherited.made_in.wrapping_add(1);
        drop(inherited);
        assert!(
            folder.join(ROOT).is_dir(),
            "a forked copy removed its parent's root"
        );
        #[cfg(unix)]
        {
            assert_eq!(sweep(temp.path(), MARK), 0, "a root in use was swept");
            drop(parents);
            assert_eq!(sweep(temp.path(), MARK), 1);
            assert!(!folder.exists());
        }
        #[cfg(not(unix))]
        drop(parents);
    }

    #[test]
    fn only_the_names_roots_are_given_are_roots_names() {
        let made = super::folder_name(3);
        assert!(is_folder_name(&made), "{made}");
        for name in [
            "wasiverse-root-12-0123456789abcdef-0",
            "wasiverse-root-1-ffffffffffffffff-12",
        ] {
            assert!(is_folder_name(name), "{name}");
        }
        for name in [
            "wasiverse-root-",
            "wasiverse-root-12-0123456789abcdef",
            "wasiverse-root-12-0123456789ABCDEF-0",
            "wasiverse-root-12-0123456789abcde-0",
            "wasiverse-root-x-0123456789abcdef-0",
            "wasiverse-root-12-0123456789abcdef-0-1",
            "wasiverse-root-elsewhere-abc",
            "other-12-0123456789abcdef-0",
        ] {
            assert!(!is_folder_name(name), "{name}");
        }
    }

    #[cfg(any(target_os = "linux", target_vendor = "apple"))]
    #[test]
    fn this_machine_marks_its_locks_with_its_boot() {
        let mark = wasiverse_core::platform::lock_mark(&std::env::temp_dir());
        assert!(mark.as_deref().is_some_and(|m| !m.is_empty()), "{mark:?}");
        assert_eq!(mark, wasiverse_core::platform::lock_mark(Path::new("/")));
    }
}
