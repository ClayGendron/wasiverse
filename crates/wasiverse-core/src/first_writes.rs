//! The pages of its starting memory that a program writes nearly every time it runs, and their
//! copying before it starts.
//!
//! On Linux, the runs of a program share the pages of its starting memory until they write to
//! them. The first write to a page stops the program while the system copies it. A page the
//! program has read before is also in the processor's own list of places, and then the system has
//! every processor at work on this process forget it, and waits for each to answer. A small run
//! writes some 150 such pages, so on a server that runs programs on several threads at once,
//! this can take longer than the programs do.
//!
//! So a few runs are looked at as they end, for the pages they wrote. The others have the pages
//! that at least half of those wrote copied before they start, while no processor knows them yet.
//!
//! A pool hands the same memory from one run to the next and keeps its pages, so nothing is done
//! there. Nor is it on other systems.
#![forbid(unsafe_code)]

use crate::platform::{copy_pages_ahead, written_pages};
use std::cmp::Reverse;
use std::io;
use std::ops::Range;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

/// How many runs are looked at before the pages are chosen, and chosen anew.
const LOOKS: u8 = 8;

/// After the first `LOOKS` runs, one in this many may be looked at, since what a server runs
/// changes. Such a run starts with no page copied, so that only what it writes is seen.
const ONE_LOOK_IN: u64 = 64;

/// The least time between two such looks. On a server with far more threads than processors, a look
/// waits for the memory of many other runs to be made and dropped, and may take a tenth of a second.
const BETWEEN_LOOKS: Duration = Duration::from_secs(5);

/// The most pages, in bytes, that a start copies. The copying of this much costs a run that
/// writes none of them about half a millisecond.
const MOST_COPIED: usize = 4 << 20;

/// What a start is the start of. The two write different pages first.
#[derive(Debug, Clone, Copy)]
pub(crate) enum StartOf {
    Run,
    Session,
}

/// What is known of a module as it starts.
#[derive(Debug, Default)]
pub(crate) struct KnownStart {
    /// It is proven to have no `start` section, so nothing of it runs as an instance is made.
    pub(crate) is_start_free: bool,
    pub(crate) first_writes: Option<Arc<FirstWrites>>,
}

/// What is known of one kind of start: a program's runs, its sessions, or those of one snapshot.
#[derive(Debug, Default)]
pub(crate) struct FirstWrites {
    starts: AtomicU64,
    /// The system does not say which pages were written, or does not copy them ahead.
    given_up: AtomicBool,
    looked: Mutex<Looked>,
    last_look: Mutex<Option<Instant>>,
    chosen: Mutex<Arc<[Range<usize>]>>,
}

/// What the runs looked at since the last choice wrote.
#[derive(Debug, Default)]
struct Looked {
    runs: u8,
    /// How many of them wrote each page.
    writers: Vec<u8>,
}

impl FirstWrites {
    /// Get `memory`, a new instance's, ready to start with. The answer is whether the run is one
    /// to look at when it ends.
    pub(crate) fn before_a_start(&self, memory: &mut [u8]) -> bool {
        if self.given_up.load(Ordering::Relaxed) {
            return false;
        }
        if self.is_one_to_look_at(Instant::now()) {
            return true;
        }
        let chosen = Arc::clone(&self.chosen.lock().unwrap_or_else(PoisonError::into_inner));
        for pages in chosen.iter() {
            // The memory may be smaller than those looked at, which had grown by their runs' ends.
            let end = pages.end.min(memory.len());
            let Some(pages) = memory.get_mut(pages.start..end) else {
                break;
            };
            if let Err(e) = copy_pages_ahead(pages) {
                self.failed(&e);
                break;
            }
        }
        false
    }

    /// Try no more where the system can never do what was asked. A process with no file number
    /// left, for one, tries again at a later run.
    fn failed(&self, e: &io::Error) {
        use io::ErrorKind::{InvalidInput, NotFound, PermissionDenied, Unsupported};
        if matches!(
            e.kind(),
            InvalidInput | NotFound | PermissionDenied | Unsupported
        ) {
            self.given_up.store(true, Ordering::Relaxed);
        }
    }

    /// Whether the run that starts `now` is one to look at.
    fn is_one_to_look_at(&self, now: Instant) -> bool {
        let n = self.starts.fetch_add(1, Ordering::Relaxed);
        if n >= u64::from(LOOKS) && !n.is_multiple_of(ONE_LOOK_IN) {
            return false;
        }
        let mut last = self
            .last_look
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let is_one = n < u64::from(LOOKS)
            || last.is_none_or(|last| now.saturating_duration_since(last) >= BETWEEN_LOOKS);
        if is_one {
            *last = Some(now);
        }
        is_one
    }

    /// Look at the memory a run leaves.
    pub(crate) fn after_a_run(&self, memory: &[u8]) {
        let mut written = Vec::new();
        let page = match written_pages(memory, |n| written.push(n)) {
            Ok(page) => page,
            Err(e) => return self.failed(&e),
        };
        let mut looked = self.looked.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(last) = written.last()
            && *last >= looked.writers.len()
        {
            looked.writers.resize(last + 1, 0);
        }
        for n in written {
            looked.writers[n] += 1;
        }
        looked.runs += 1;
        if looked.runs == LOOKS {
            let chosen = choose(&looked.writers, page);
            *looked = Looked::default();
            *self.chosen.lock().unwrap_or_else(PoisonError::into_inner) = chosen;
        }
    }
}

/// The ranges of bytes to copy, given how many of [`LOOKS`] runs wrote each page: the pages at least
/// half of them wrote, and the most written ones first when there are too many.
fn choose(writers: &[u8], page: usize) -> Arc<[Range<usize>]> {
    let mut pages: Vec<usize> = (0..writers.len())
        .filter(|n| writers[*n] >= LOOKS / 2)
        .collect();
    pages.sort_by_key(|n| Reverse(writers[*n]));
    pages.truncate(MOST_COPIED / page);
    pages.sort_unstable();
    let mut chosen: Vec<Range<usize>> = Vec::new();
    for n in pages {
        match chosen.last_mut() {
            Some(last) if last.end == n * page => last.end += page,
            _ => chosen.push(n * page..(n + 1) * page),
        }
    }
    chosen.into()
}

#[cfg(test)]
mod tests {
    use super::*;

    const PAGE: usize = 4096;

    /// The chosen ranges, by the numbers of their first page and of the page after their last.
    fn chosen(writers: &[u8]) -> Vec<(usize, usize)> {
        let ranges = choose(writers, PAGE);
        let by_page = |r: &Range<usize>| (r.start / PAGE, r.end / PAGE);
        ranges.iter().map(by_page).collect()
    }

    #[test]
    fn the_pages_half_of_the_runs_wrote_are_chosen_and_neighbours_are_one_range() {
        let half = LOOKS / 2;
        let writers = [LOOKS, half, half - 1, 0, half, 1, LOOKS, LOOKS];
        assert_eq!(chosen(&writers), [(0, 2), (4, 5), (6, 8)]);
        assert_eq!(chosen(&[]), []);
    }

    #[test]
    fn the_first_runs_are_looked_at_and_then_one_in_many_with_time_between() {
        let first_writes = FirstWrites::default();
        let start = Instant::now();
        let looks = |now: Instant, runs: u64| {
            let is_one = |_: &u64| first_writes.is_one_to_look_at(now);
            (0..runs).filter(is_one).collect::<Vec<u64>>()
        };
        assert_eq!(looks(start, ONE_LOOK_IN), [0, 1, 2, 3, 4, 5, 6, 7]);
        assert!(looks(start, 10 * ONE_LOOK_IN).is_empty());
        let later = start + BETWEEN_LOOKS;
        assert_eq!(looks(later, 10 * ONE_LOOK_IN), [0]);
        assert!(looks(later, 10 * ONE_LOOK_IN).is_empty());
    }

    #[test]
    fn no_more_pages_are_chosen_than_a_start_may_copy_and_the_most_written_come_first() {
        let most = MOST_COPIED / PAGE;
        let mut writers = vec![LOOKS / 2; 2 * most];
        writers[7..7 + most].fill(LOOKS - 1);
        assert_eq!(chosen(&writers), [(7, 7 + most)]);
        writers.fill(LOOKS);
        assert_eq!(chosen(&writers), [(0, most)]);
    }
}
