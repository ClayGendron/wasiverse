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
//! it. It is made under another name, locked, and only then given its name, so a `lock` that
//! can be taken is never one whose maker is still at work. It is removed only once `root/` is
//! gone, so a removal that stops part way is finished by a later sweep.

use crate::Error;
use crate::options::invalid;
use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use wasiverse_core::error::CoreError;
use wasiverse_core::grants::PrivateRoots;
use wasiverse_core::platform::{
    OwnPrivateDir, create_held_lock, create_private_dir, is_out_of_files, lock_mark, out_of_files,
    remove_empty_dir, take_free_lock,
};

/// The start of every private root's folder name.
const NAME_PREFIX: &str = "wasiverse-root-";
/// The lock file's name in a root's folder.
const LOCK: &str = "lock";
/// The lock file's name while it is made, before it is locked.
const NEW_LOCK: &str = "lock-new";
/// The program's `/` in a root's folder.
const ROOT: &str = "root";

/// The most entries of the temporary folder one sweep reads, so a huge folder cannot stall a call.
const SWEEP_READS: usize = 65_536;
/// The most left-looking roots one sweep tries to lock.
const SWEEP_TRIES: usize = 16;
/// The most left roots one sweep removes, so the cost of removing them is spread across calls.
const SWEEP_REMOVES: usize = 2;
/// How long after a sweep that found no left root the process sweeps no more, so that a server
/// that gives each run a root does not read the temporary folder for each.
const SWEEP_REST: Duration = Duration::from_secs(1);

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
        let mark = lock_mark(&temp).map_err(|_| no_file_free())?;
        let scratch = Self::new_in(&temp, mark.as_deref())?;
        if let Some(mark) = &mark {
            sweep_at_most_so_often(&temp, mark, &FOUND_NONE_AT, milliseconds_now());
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
        // ever removes it. But one made while no file is free could not be removed at its end
        // either, and the program it is for could not start.
        let lock = match mark.map(|mark| make_lock(&folder, mark)) {
            Some(Err(e)) if is_out_of_files(&e) => {
                let _ = remove_empty_dir(&folder);
                return Err(no_file_free());
            }
            lock => lock.and_then(Result::ok),
        };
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

fn no_file_free() -> Error {
    Error::from_core(CoreError::Io(out_of_files("making a private root failed")))
}

/// Make the lock file in `folder`, lock it, and only then give it its name, so that no sweep
/// ever finds a `lock` that is free while its maker is still at work. No lock file is left when any
/// step fails.
fn make_lock(folder: &Path, mark: &str) -> std::io::Result<File> {
    let made = folder.join(NEW_LOCK);
    let lock = create_held_lock(&made, mark)?;
    if let Err(e) = std::fs::rename(&made, folder.join(LOCK)) {
        drop(lock);
        let _ = std::fs::remove_file(&made);
        return Err(e);
    }
    Ok(lock)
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
    /// held, so no sweep starts on it. The lock file and the folder go only once the root is
    /// gone: what cannot be removed keeps its lock file, now free, so a later sweep tries again.
    fn drop(&mut self) {
        if std::process::id() != self.made_in {
            return;
        }
        let removed = OwnPrivateDir::open(&self.folder).and_then(|dir| dir.remove_tree(ROOT));
        let had_lock = self.lock.take().is_some();
        if removed.is_ok() {
            if had_lock {
                let _ = std::fs::remove_file(self.folder.join(LOCK));
            }
            let _ = remove_empty_dir(&self.folder);
        }
    }
}

/// When a sweep last found no left root, in milliseconds since 1970, or 0. It is a plain number
/// for the reason [`REMOVING_IN`] is one.
static FOUND_NONE_AT: AtomicU64 = AtomicU64::new(0);

fn milliseconds_now() -> u64 {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.map_or(0, |d| u64::try_from(d.as_millis()).unwrap_or(0))
}

/// Sweep `temp`, unless a sweep found no left root less than [`SWEEP_REST`] before `now`.
fn sweep_at_most_so_often(temp: &Path, mark: &str, found_none_at: &AtomicU64, now: u64) -> usize {
    // A clock that was set back counts as time that passed.
    let since = now.checked_sub(found_none_at.load(Ordering::Relaxed));
    if since.is_some_and(|ms| Duration::from_millis(ms) < SWEEP_REST) {
        return 0;
    }
    let claimed = sweep(temp, mark);
    let none_at = if claimed == Some(0) { now } else { 0 };
    found_none_at.store(none_at, Ordering::Relaxed);
    claimed.unwrap_or(0)
}

/// Claim some of the private roots in `temp` that no process uses any more, and hand them to a
/// thread of their own to remove, so that the caller does not wait on trees of any size.
/// Returns how many were claimed, and nothing when it did not look. A root is claimed only when its folder has a private root's
/// name and is a real folder of this user's that no one else may open, and its lock file is a
/// plain file of this user's, not a link, that carries `mark`, and whose lock can be taken.
/// Anything else is left as it is, which is the safe side.
///
/// One removal runs at a time in a process, and a sweep while one runs does not look. The thread
/// holds each claimed root's lock until that root is removed. When the process ends first, the
/// thread ends with it, the locks are let go, and what is left, its lock file with it, is
/// finished by a later sweep. A forked copy of the process has no such thread: the mark of a
/// running removal names the process it runs in, so the copy can sweep for itself, and the
/// locks its copied descriptors hold keep those roots claimed while the copy lives.
fn sweep(temp: &Path, mark: &str) -> Option<usize> {
    let pid = std::process::id();
    let running = REMOVING_IN.load(Ordering::Acquire);
    if running == pid
        || REMOVING_IN
            .compare_exchange(running, pid, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
    {
        return None;
    }
    let claimed = claim_left(temp, mark);
    let count = claimed.as_ref().map(Vec::len);
    let claimed = claimed.unwrap_or_default();
    let spawned = !claimed.is_empty()
        && std::thread::Builder::new()
            .name("wasiverse-sweep".to_string())
            .spawn(move || {
                #[cfg(test)]
                tests::wait_while_held();
                for left in claimed {
                    left.remove();
                }
                end_removal(pid);
            })
            .is_ok();
    if !spawned {
        end_removal(pid);
        // Those a thread could not be started for are let go of, and are still there.
        return count.filter(|count| *count == 0);
    }
    count
}

/// Claim at most [`SWEEP_REMOVES`] left roots among the first [`SWEEP_READS`] entries of `temp`,
/// trying at most [`SWEEP_TRIES`] of them, in a random order so that roots still in use cannot
/// hide the left ones behind them. Nothing when `temp` cannot be read.
fn claim_left(temp: &Path, mark: &str) -> Option<Vec<Left>> {
    let entries = std::fs::read_dir(temp).ok()?;
    let mut names: Vec<String> = entries
        .take(SWEEP_READS)
        .filter_map(|entry| entry.ok()?.file_name().into_string().ok())
        .filter(|name| is_folder_name(name))
        .collect();
    let order = std::collections::hash_map::RandomState::new();
    names.sort_by_cached_key(|name| std::hash::BuildHasher::hash_one(&order, name));
    let left = names
        .iter()
        .take(SWEEP_TRIES)
        .filter_map(|name| Left::claim(&temp.join(name), mark))
        .take(SWEEP_REMOVES);
    Some(left.collect())
}

/// The process a removal thread runs in, or 0 when none runs. It is a plain number, not a lock,
/// so a process forked while a sweep is under way finds no lock held by a thread it does not
/// have.
static REMOVING_IN: AtomicU32 = AtomicU32::new(0);

fn end_removal(pid: u32) {
    let _ = REMOVING_IN.compare_exchange(pid, 0, Ordering::AcqRel, Ordering::Acquire);
}

/// A private root no process uses, held by its lock and by its folder's handle until it is
/// removed.
struct Left {
    path: PathBuf,
    folder: OwnPrivateDir,
    lock: File,
}

impl Left {
    /// Claim the private root in `path` if no process uses it.
    fn claim(path: &Path, mark: &str) -> Option<Self> {
        // A `root` that is there and is not a folder is never removed, so it is not claimed.
        if std::fs::symlink_metadata(path.join(ROOT)).is_ok_and(|m| !m.file_type().is_dir()) {
            return None;
        }
        let folder = OwnPrivateDir::open(path).ok()?;
        let lock = take_free_lock(&folder, LOCK, mark)?;
        Some(Self {
            path: path.to_path_buf(),
            folder,
            lock,
        })
    }

    /// Remove the root, then its lock file and its folder. The lock file stays when the root
    /// cannot be removed whole, so a later sweep tries again.
    fn remove(self) {
        let Self { path, folder, lock } = self;
        if folder.remove_tree(ROOT).is_err() {
            return;
        }
        drop(lock);
        let _ = folder.remove_file(LOCK);
        drop(folder);
        let _ = remove_empty_dir(&path);
    }
}

#[cfg(test)]
mod tests {
    use super::{LOCK, ROOT, Scratch, is_folder_name};
    use std::path::{Path, PathBuf};

    const MARK: &str = "this boot";

    /// Whether removal threads wait before they start, so a test can see what a sweep leaves
    /// for them.
    static HELD: (std::sync::Mutex<bool>, std::sync::Condvar) =
        (std::sync::Mutex::new(false), std::sync::Condvar::new());

    pub(super) fn wait_while_held() {
        let mut held = HELD.0.lock().unwrap_or_else(|e| e.into_inner());
        while *held {
            held = HELD.1.wait(held).unwrap_or_else(|e| e.into_inner());
        }
    }

    fn hold(on: bool) {
        *HELD.0.lock().unwrap_or_else(|e| e.into_inner()) = on;
        HELD.1.notify_all();
    }

    /// Sweep `temp`, and wait until the removal it started has ended. Returns how many roots it
    /// claimed.
    fn sweep(temp: &Path, mark: &str) -> usize {
        let claimed = super::sweep(temp, mark).unwrap_or(0);
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        while super::REMOVING_IN.load(std::sync::atomic::Ordering::Acquire) != 0 {
            assert!(
                std::time::Instant::now() < deadline,
                "a removal did not end"
            );
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        claimed
    }

    /// One test at a time: a process another test starts holds, from its fork to its exec, a copy
    /// of every descriptor open in this process, and with it every lock, for a moment.
    fn serial() -> std::sync::MutexGuard<'static, ()> {
        static SERIAL: std::sync::Mutex<()> = std::sync::Mutex::new(());
        SERIAL.lock().unwrap_or_else(|e| e.into_inner())
    }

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
        let _serial = serial();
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

    /// After a sweep that found nothing, the next comes a while later. One that found a root is
    /// followed by another at once, and so is one after the clock was set back.
    #[test]
    fn a_sweep_that_found_nothing_is_not_made_again_at_once() {
        let _serial = serial();
        let temp = tempfile::tempdir().expect("a folder");
        let none_at = std::sync::atomic::AtomicU64::new(0);
        let sweep_at = |now: u64| {
            let claimed = super::sweep_at_most_so_often(temp.path(), MARK, &none_at, now);
            while super::REMOVING_IN.load(std::sync::atomic::Ordering::Acquire) != 0 {
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            claimed
        };
        let rest = super::SWEEP_REST.as_millis() as u64;
        assert_eq!(sweep_at(5 * rest), 0);
        for _ in 0..3 {
            left_root(temp.path());
        }
        assert_eq!(sweep_at(6 * rest - 1), 0);
        assert_eq!(roots_in(temp.path()).len(), 3);
        assert_eq!((sweep_at(6 * rest), sweep_at(6 * rest)), (2, 1));
        assert_eq!(sweep_at(6 * rest + 1), 0);
        left_root(temp.path());
        assert_eq!(sweep_at(2 * rest), 1);
        // A sweep that did not look, since a removal was under way, found nothing out.
        left_root(temp.path());
        super::REMOVING_IN.store(std::process::id(), std::sync::atomic::Ordering::Release);
        let now = 9 * rest;
        let looked = super::sweep_at_most_so_often(temp.path(), MARK, &none_at, now);
        super::end_removal(std::process::id());
        assert_eq!((looked, sweep_at(now + 1)), (0, 1));
    }

    #[test]
    fn a_root_where_no_lock_is_trusted_has_no_lock_file_and_is_never_swept() {
        let _serial = serial();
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
        let _serial = serial();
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
        let _serial = serial();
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
        let _serial = serial();
        let temp = tempfile::tempdir().expect("a folder");
        // No lock file.
        let no_lock = left_root(temp.path());
        std::fs::remove_file(no_lock.join(LOCK)).expect("removed");
        // A lock made under another boot, or on another machine.
        let other_boot = left_root(temp.path());
        std::fs::write(other_boot.join(LOCK), b"another boot").expect("written");
        // A lock file not yet given its name, as when its maker was killed before it locked it.
        let unnamed = left_root(temp.path());
        std::fs::rename(unnamed.join(LOCK), unnamed.join(super::NEW_LOCK)).expect("renamed");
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
        assert!(unnamed.join(ROOT).is_dir());
    }

    #[test]
    fn a_root_is_removed_where_it_was_made_and_kept_in_any_other_process() {
        let _serial = serial();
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
    fn a_sweep_hands_the_removal_to_a_thread_that_holds_the_lock_until_it_ends() {
        let _serial = serial();
        let temp = tempfile::tempdir().expect("a folder");
        let left = left_root(temp.path());
        hold(true);
        let claimed = super::sweep(temp.path(), MARK);
        // The sweep has returned and the root is still all there, claimed by the thread.
        let whole = left.join(ROOT).join("tmp").join("work").is_file();
        let free = wasiverse_core::platform::OwnPrivateDir::open(&left)
            .ok()
            .and_then(|dir| wasiverse_core::platform::take_free_lock(&dir, LOCK, MARK))
            .is_some();
        // A second sweep while one removal runs claims nothing.
        let second = super::sweep(temp.path(), MARK);
        hold(false);
        let after = sweep(temp.path(), MARK);
        assert_eq!((claimed, whole, free, second), (Some(1), true, false, None));
        assert_eq!(after, 0);
        assert!(!left.exists(), "the thread did not remove the root");
    }

    #[test]
    fn a_removal_that_stopped_after_the_root_went_is_finished_by_a_later_sweep() {
        let _serial = serial();
        let temp = tempfile::tempdir().expect("a folder");
        let left = left_root(temp.path());
        std::fs::remove_dir_all(left.join(ROOT)).expect("removed");
        assert!(left.join(LOCK).is_file());
        assert_eq!(sweep(temp.path(), MARK), 1);
        assert!(!left.exists());
    }

    #[cfg(unix)]
    #[test]
    fn a_left_root_holding_folders_shut_to_their_owner_is_removed_whole() {
        let _serial = serial();
        use std::os::unix::fs::PermissionsExt;
        let temp = tempfile::tempdir().expect("a folder");
        let left = left_root(temp.path());
        let shut = left.join(ROOT).join("tmp").join("shut");
        let read_only = left.join(ROOT).join("read-only");
        std::fs::create_dir_all(shut.join("inner")).expect("a folder");
        std::fs::write(shut.join("inner").join("file"), b"x").expect("a file");
        std::fs::create_dir_all(read_only.join("deep")).expect("a folder");
        std::fs::write(read_only.join("file"), b"x").expect("a file");
        std::fs::write(read_only.join("deep").join("file"), b"x").expect("a file");
        let mode = |path: &Path, mode| {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).expect("set");
        };
        mode(&read_only.join("deep"), 0o555);
        mode(&read_only, 0o555);
        mode(&shut.join("inner"), 0o000);
        mode(&shut, 0o000);
        let removed = sweep(temp.path(), MARK);
        if left.exists() {
            for (path, m) in [(&shut, 0o700), (&read_only, 0o700)] {
                let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(m));
            }
        }
        assert_eq!(removed, 1);
        assert!(!left.exists(), "a root with shut folders was left");
    }

    /// Set or clear the flag that keeps a file from being removed, even by its owner.
    #[cfg(target_vendor = "apple")]
    fn pin(path: &Path, on: bool) {
        let status = std::process::Command::new("chflags")
            .arg(if on { "uchg" } else { "nouchg" })
            .arg(path)
            .status()
            .expect("chflags");
        assert!(status.success());
    }

    #[cfg(target_vendor = "apple")]
    #[test]
    fn a_root_its_maker_cannot_remove_keeps_its_lock_file_for_a_later_sweep() {
        let _serial = serial();
        let temp = tempfile::tempdir().expect("a folder");
        let scratch = Scratch::new_in(temp.path(), Some(MARK)).expect("a private root");
        let folder = scratch.folder.clone();
        let pinned = scratch.path().join("tmp").join("pinned");
        std::fs::write(&pinned, b"x").expect("a file");
        pin(&pinned, true);
        drop(scratch);
        let kept = folder.join(LOCK).is_file();
        pin(&pinned, false);
        assert!(kept, "the lock file went with the root still there");
        assert_eq!(sweep(temp.path(), MARK), 1);
        assert!(!folder.exists());
    }

    #[test]
    fn only_the_names_roots_are_given_are_roots_names() {
        let _serial = serial();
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
        let _serial = serial();
        let mark =
            |folder: &Path| wasiverse_core::platform::lock_mark(folder).expect("a free file");
        let here = mark(&std::env::temp_dir());
        assert!(here.as_deref().is_some_and(|m| !m.is_empty()), "{here:?}");
        assert_eq!(here, mark(Path::new("/")));
    }
}
