//! The files this process has read whole and found to match their pins, each with what told it
//! from any other state of the file at that moment.

use std::borrow::Cow;
use std::collections::BTreeMap;
use std::fs::File;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{RwLock, TryLockResult};
#[cfg(test)]
use std::sync::{RwLockReadGuard, RwLockWriteGuard};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// How old a file's times must be before the file is remembered. Some file systems keep coarse
/// times, and a second write within one tick leaves the same ones.
const SETTLED: Duration = Duration::from_secs(2);

/// How many times a busy table is tried before the file is read instead. Another thread holds it
/// for one line's writing.
const TRIES: usize = 8;

/// What tells one state of a file from another: which file it is, its size, and the times of its
/// last write and its last change, in nanoseconds. A program that writes a file can set the first
/// of the two times back, but not the second. It is read from an open handle, so it is of the
/// file that is read.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Stamp {
    device: u64,
    inode: u64,
    size: u64,
    written: i128,
    pub(crate) changed: i128,
}

impl Stamp {
    /// The state of the file `file` is open on, or `None` when it cannot be read.
    pub(crate) fn of(file: &File) -> Option<Self> {
        let at = |secs: i64, nanos: i64| i128::from(secs) * 1_000_000_000 + i128::from(nanos);
        let meta = file.metadata().ok()?;
        Some(Self {
            device: meta.dev(),
            inode: meta.ino(),
            size: meta.size(),
            written: at(meta.mtime(), meta.mtime_nsec()),
            changed: at(meta.ctime(), meta.ctime_nsec()),
        })
    }

    /// Whether the file had been left alone for long enough at `now`.
    pub(crate) fn settled(&self, now: SystemTime) -> bool {
        let now = now
            .duration_since(UNIX_EPOCH)
            .map_or(0, |since| since.as_nanos() as i128);
        now - self.written.max(self.changed) >= SETTLED.as_nanos() as i128
    }
}

/// What this process knows of the file at one path.
#[derive(Default)]
pub(crate) struct Known {
    /// The pin the file matched, its state when it did, and how many refusals the table had
    /// missed by then.
    matched: Option<(String, Stamp, u64)>,
    /// How many times a check has refused the file.
    refused: u64,
}

/// Each file by its whole path.
type Checked = BTreeMap<PathBuf, Known>;

/// The name the table has a file under. A store may be named from the working folder, and its
/// files are asked for by their whole paths later.
fn whole(path: &Path) -> Cow<'_, Path> {
    if path.is_absolute() {
        return Cow::Borrowed(path);
    }
    std::path::absolute(path).map_or(Cow::Borrowed(path), Cow::Owned)
}

/// Lookups share the lock, so starts that arrive together do not make each other read a file again.
static CHECKED: RwLock<Checked> = RwLock::new(Checked::new());

/// How many refusals found the table held, and so could not be written there. A match is good only
/// while this stays as it was, so such a refusal has every file read again.
static MISSED: AtomicU64 = AtomicU64::new(0);

/// How many times a file had been refused at one moment, for [`remember`] to compare.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Refusals {
    of_the_file: u64,
    missed: u64,
}

/// The table as `lock` gives it, or `None` while another thread keeps it. It is tried and never
/// waited for: a process forked while a thread held the lock would wait for ever.
fn table<G>(lock: impl Fn() -> TryLockResult<G>) -> Option<G> {
    for _ in 0..TRIES {
        if let Ok(table) = lock() {
            return Some(table);
        }
        std::thread::yield_now();
    }
    None
}

/// Whether the file at `path` was read whole, matched `pin`, is still in the state `stamp`, and
/// has been refused by no check since.
pub(crate) fn remembers(path: &Path, pin: &str, stamp: &Stamp) -> bool {
    let path = &*whole(path);
    table(|| CHECKED.try_read()).is_some_and(|checked| {
        checked
            .get(path)
            .and_then(|known| known.matched.as_ref())
            .is_some_and(|(matched, then, missed)| {
                matched == pin && then == stamp && *missed == MISSED.load(Ordering::SeqCst)
            })
    })
}

/// How many times the file at `path` has been refused, asked before it is read. `None` while
/// another thread keeps the table.
pub(crate) fn refusals(path: &Path) -> Option<Refusals> {
    let path = &*whole(path);
    table(|| CHECKED.try_read()).map(|checked| Refusals {
        of_the_file: checked.get(path).map_or(0, |known| known.refused),
        missed: MISSED.load(Ordering::SeqCst),
    })
}

/// Remember that the file at `path` matched `pin` in the state `stamp`, unless a check has refused
/// it since `seen`, which was asked before the file was read.
pub(crate) fn remember(path: &Path, pin: &str, stamp: Stamp, seen: Refusals) {
    if let Some(mut checked) = table(|| CHECKED.try_write()) {
        let known = checked.entry(whole(path).into_owned()).or_default();
        if known.refused == seen.of_the_file {
            known.matched = Some((pin.to_string(), stamp, seen.missed));
        }
    }
}

/// Forget that the file at `path` matched `pin`, since a check that read it has refused it. A
/// change the file system records in none of the file's times is found only by such a read.
pub(crate) fn refuse(path: &Path, pin: &str) {
    let Some(mut checked) = table(|| CHECKED.try_write()) else {
        MISSED.fetch_add(1, Ordering::SeqCst);
        return;
    };
    let known = checked.entry(whole(path).into_owned()).or_default();
    known.refused += 1;
    known.matched.take_if(|(matched, ..)| matched == pin);
}

/// Hold the table as another thread that writes to it would, for a test of what a check does then.
#[cfg(test)]
pub(crate) fn hold() -> RwLockWriteGuard<'static, Checked> {
    CHECKED.write().unwrap()
}

/// Hold the table as another thread that looks a file up would.
#[cfg(test)]
pub(crate) fn hold_to_look() -> RwLockReadGuard<'static, Checked> {
    CHECKED.read().unwrap()
}
