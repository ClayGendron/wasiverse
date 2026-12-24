//! The pages of its starting memory that a program writes nearly every time it runs, and their
//! copying before it does.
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
//! A session goes on to write other pages in its later turns, and those are learned by themselves.
//! They too are copied before the program runs, as its first turn begins, when most sessions of
//! late had more than one turn. The opening does not copy them. A caller may open a session on the
//! thread that answers all its requests, and one opened ahead may never be used.
//!
//! A pool hands the same memory from one run to the next and keeps its pages, so nothing is done
//! there. Nor is it on other systems.
#![forbid(unsafe_code)]

use crate::platform::{copy_pages_ahead, written_pages};
use std::cmp::Reverse;
use std::io;
use std::ops::Range;
use std::sync::atomic::{AtomicI32, Ordering::Relaxed};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

/// How many runs are looked at before the pages are chosen, and chosen anew.
const LOOKS: u8 = 8;

/// After many looks, one run in this many may be looked at, since what a server runs changes.
/// Such a run starts with no page copied, so that only what it writes is seen. Early on more are:
/// the first runs of a server are often there to warm it, and show little of what comes after.
const ONE_LOOK_IN: u64 = 64;

/// How much longer than a look the time without one is after it. On a server with far more
/// threads than processors, a look waits for the memory of many other runs to be made and
/// dropped, and may take a tenth of a second.
const REST_FOR_A_LOOK: u32 = 200;

/// The longest time without a look.
const LONGEST_REST: Duration = Duration::from_secs(5);

/// The most pages, in bytes, that a start copies of those one kind of start writes. To copy this
/// much takes about two milliseconds, and a program that writes it all takes longer for that by
/// itself.
const MOST_COPIED: usize = 16 << 20;

/// How many turns after its first a session is looked at for.
const LATER_TURNS: u8 = 16;

/// How far the count of sessions that went on past their first turn, less those that did not,
/// goes to either side. So what the last few sessions did decides.
const MOST_COUNTED: i32 = 8;

/// What a start is the start of. The two write different pages first.
#[derive(Debug, Clone, Copy)]
pub(crate) enum StartOf {
    Run,
    Session,
}

/// What is known of a module as it starts.
#[derive(Debug, Default)]
pub(crate) struct KnownStart {
    /// The module is proven to have no `start` section. Nothing of it runs as an instance is made
    /// then, and every instance starts with the same memory.
    pub(crate) is_start_free: bool,
    /// The module's own number, when it is remembered and proven so.
    pub(crate) starts_as: Option<u64>,
    pub(crate) writes: Option<Writes>,
}

/// What is known of the starts from one memory, a program's own or a snapshot's.
#[derive(Debug, Clone)]
pub(crate) struct Writes {
    runs: Arc<FirstWrites>,
    first_turns: Arc<FirstWrites>,
    later_turns: Arc<FirstWrites>,
    /// How many of the last sessions went on past their first turn, less those that did not.
    went_on: Arc<AtomicI32>,
}

impl Default for Writes {
    fn default() -> Self {
        let first_writes = || Arc::new(FirstWrites::new(MOST_COPIED));
        Self {
            runs: first_writes(),
            first_turns: first_writes(),
            later_turns: first_writes(),
            went_on: Arc::default(),
        }
    }
}

/// What is known of one kind of start: a program's runs, or its sessions' first turns or later
/// ones.
#[derive(Debug)]
struct FirstWrites {
    /// The most bytes that are copied.
    most: usize,
    known: Mutex<Known>,
}

#[derive(Debug)]
struct Known {
    starts: u64,
    looks: u64,
    /// The number of the start last looked at.
    last_look: u64,
    /// No look begins before this.
    rested_at: Option<Instant>,
    /// The system does not say which pages were written, or does not copy them ahead.
    given_up: bool,
    /// How many runs were looked at since the last choice, and how many of them wrote each page.
    looked: u8,
    writers: Vec<u8>,
    chosen: Arc<[Range<usize>]>,
}

impl Known {
    /// Whether the run that starts `now` is one to look at.
    fn is_one_to_look_at(&mut self, now: Instant) -> bool {
        let n = self.starts;
        self.starts += 1;
        let is_one = self.looks < u64::from(LOOKS)
            || n - self.last_look >= self.looks.min(ONE_LOOK_IN)
                && self.rested_at.is_none_or(|at| now >= at);
        if is_one {
            self.looks += 1;
            self.last_look = n;
        }
        is_one
    }
}

impl FirstWrites {
    fn new(most: usize) -> Self {
        Self {
            most,
            known: Mutex::new(Known {
                starts: 0,
                looks: 0,
                last_look: 0,
                rested_at: None,
                given_up: false,
                looked: 0,
                writers: Vec::new(),
                chosen: Arc::default(),
            }),
        }
    }

    fn known(&self) -> MutexGuard<'_, Known> {
        self.known.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Whether the start that comes now is one to look at, or `None` when there is nothing to do
    /// for any.
    fn is_next_looked_at(&self) -> Option<bool> {
        let mut known = self.known();
        (!known.given_up).then(|| known.is_one_to_look_at(Instant::now()))
    }

    /// A start that was to be looked at came to nothing that could be, so another is.
    fn give_a_look_back(&self) {
        let mut known = self.known();
        known.looks = known.looks.saturating_sub(1);
    }

    /// Get `memory` ready for what is about to start in it. The answer is a look, when this is
    /// one to look at as it ends.
    fn before(self: &Arc<Self>, memory: &mut [u8]) -> Option<Look> {
        match self.is_next_looked_at()? {
            true => self.look(memory),
            false => {
                self.copy_ahead(memory);
                None
            }
        }
    }

    /// Copy the pages of `memory` that were chosen.
    fn copy_ahead(&self, memory: &mut [u8]) {
        let (n, chosen) = {
            let known = self.known();
            (known.starts, Arc::clone(&known.chosen))
        };
        // Starts at the same time each begin at another place, or they would all wait for the
        // same page, one after the other, all the way.
        let first = place_of(n, chosen.len());
        for pages in chosen[first..].iter().chain(&chosen[..first]) {
            // The memory may be smaller than those looked at, which had grown by their runs' ends.
            let end = pages.end.min(memory.len());
            let Some(pages) = memory.get_mut(pages.start..end) else {
                continue;
            };
            if let Err(e) = copy_pages_ahead(pages) {
                self.failed(&e);
                break;
            }
        }
    }

    /// Look at what runs next in `memory`.
    fn look(self: &Arc<Self>, memory: &[u8]) -> Option<Look> {
        let mut before = Vec::new();
        if let Err(e) = written_pages(memory, |n| before.push(n)) {
            self.failed(&e);
            return None;
        }
        Some(Look {
            of: Arc::clone(self),
            before,
        })
    }

    /// Try no more where the system can never do what was asked. A process with no file number
    /// left, for one, tries again at a later run.
    fn failed(&self, e: &io::Error) {
        use io::ErrorKind::{InvalidInput, NotFound, PermissionDenied, Unsupported};
        if matches!(
            e.kind(),
            InvalidInput | NotFound | PermissionDenied | Unsupported
        ) {
            self.known().given_up = true;
        }
    }

    /// Count the pages `written`, of `page` bytes each, that a look which began at `began` found.
    fn add(&self, written: &[usize], page: usize, began: Instant) {
        let mut known = self.known();
        if let Some(last) = written.last()
            && *last >= known.writers.len()
        {
            known.writers.resize(last + 1, 0);
        }
        for n in written {
            known.writers[*n] += 1;
        }
        known.looked += 1;
        if known.looked == LOOKS {
            known.chosen = choose(&known.writers, self.most / page, page);
            known.writers = Vec::new();
            known.looked = 0;
        }
        let now = Instant::now();
        let rest = (now.duration_since(began) * REST_FOR_A_LOOK).min(LONGEST_REST);
        known.rested_at = now.checked_add(rest);
    }
}

/// A look at one run, or at some turns of a session, from before it to its end.
#[derive(Debug)]
struct Look {
    of: Arc<FirstWrites>,
    /// The pages that were written or copied before it, in order.
    before: Vec<usize>,
}

impl Look {
    /// Take the pages written in `memory` since the look began.
    fn end(self, memory: &[u8]) {
        let began = Instant::now();
        let mut written = Vec::new();
        let mut before = self.before.iter().copied().peekable();
        let page = written_pages(memory, |n| {
            while before.next_if(|b| *b < n).is_some() {}
            if before.next_if_eq(&n).is_none() {
                written.push(n);
            }
        });
        match page {
            Ok(page) => self.of.add(&written, page, began),
            Err(e) => self.of.failed(&e),
        }
    }
}

/// The looks at one instance's memory: at its run, or at its session's turns.
#[derive(Debug, Default)]
pub(crate) struct Looks {
    /// At the run, or at the first turn.
    first: Option<Look>,
    /// Of a session that has had one turn or none.
    session: Option<NewSession>,
    /// At the later turns, and how many of them are left.
    later: Option<(Look, u8)>,
    turns: u8,
}

/// A session that has not gone on past its first turn.
#[derive(Debug)]
struct NewSession {
    writes: Writes,
    /// Its first turn is to be looked at.
    looks_at_first: bool,
    /// Its later turns are to be looked at.
    looks_at_later: bool,
}

impl NewSession {
    /// Count whether it went on past its first turn.
    fn count(&self, went_on: bool) {
        let by = if went_on { 1 } else { -1 };
        let count = |n: i32| Some((n + by).clamp(-MOST_COUNTED, MOST_COUNTED));
        // The count says what was usual of late, and no other memory hangs on it.
        let _ = self.writes.went_on.try_update(Relaxed, Relaxed, count);
    }
}

impl Looks {
    /// Get `memory`, a new instance's, ready to start with.
    pub(crate) fn before_a_start(writes: Writes, start_of: StartOf, memory: &mut [u8]) -> Self {
        match start_of {
            StartOf::Run => Self {
                first: writes.runs.before(memory),
                ..Self::default()
            },
            StartOf::Session => {
                let is_looked_at = writes.first_turns.is_next_looked_at();
                if is_looked_at == Some(false) {
                    writes.first_turns.copy_ahead(memory);
                }
                Self {
                    session: Some(NewSession {
                        looks_at_first: is_looked_at == Some(true),
                        looks_at_later: writes.later_turns.is_next_looked_at() == Some(true),
                        writes,
                    }),
                    ..Self::default()
                }
            }
        }
    }

    /// Whether [`Looks::before_a_turn`] has anything to do.
    pub(crate) fn is_due_before_a_turn(&mut self) -> bool {
        self.turns = self.turns.saturating_add(1);
        self.session.is_some()
    }

    /// Get `memory` ready for a session's first turn, or for its second.
    pub(crate) fn before_a_turn(&mut self, memory: &mut [u8]) {
        let Some(session) = &self.session else {
            return;
        };
        if self.turns == 1 {
            // A session looked at for some turns has the pages copied that the others write, which
            // are then not counted. So nearly every session has most of them.
            if !session.looks_at_later && session.writes.went_on.load(Relaxed) > 0 {
                session.writes.later_turns.copy_ahead(memory);
            }
            if session.looks_at_first {
                self.first = session.writes.first_turns.look(memory);
            }
            return;
        }
        session.count(true);
        if session.looks_at_later {
            let look = session.writes.later_turns.look(memory);
            self.later = look.map(|look| (look, LATER_TURNS));
        }
        self.session = None;
    }

    /// Whether [`Looks::after_a_turn`] has anything to do.
    pub(crate) fn is_due_after_a_turn(&mut self) -> bool {
        if let Some((_, left)) = &mut self.later {
            *left = left.saturating_sub(1);
        }
        self.first.is_some() || matches!(self.later, Some((_, 0)))
    }

    /// Look at the `memory` a run or a turn leaves, where a look is at its end.
    pub(crate) fn after_a_turn(&mut self, memory: &[u8]) {
        if let Some(look) = self.first.take() {
            look.end(memory);
        }
        if let Some((look, _)) = self.later.take_if(|(_, left)| *left == 0) {
            look.end(memory);
        }
    }

    /// Whether [`Looks::at_the_end`] has anything to do.
    pub(crate) fn is_due_at_the_end(&self) -> bool {
        self.later.is_some() || self.session.is_some()
    }

    /// The session has had its last turn, before as many as were to be looked at.
    pub(crate) fn at_the_end(&mut self, memory: &[u8]) {
        if let Some((look, _)) = self.later.take() {
            look.end(memory);
        }
        if let Some(session) = self.session.take() {
            session.count(false);
            if session.looks_at_first && self.turns == 0 {
                session.writes.first_turns.give_a_look_back();
            }
            if session.looks_at_later {
                session.writes.later_turns.give_a_look_back();
            }
        }
    }
}

/// The place, among `places`, where the start numbered `n` begins. Starts that follow one another
/// begin far apart.
fn place_of(n: u64, places: usize) -> usize {
    // The golden ratio's part after the point, of 2 to the 64th.
    const FAR_APART: u64 = 0x9E37_79B9_7F4A_7C15;
    let part = u128::from(n.wrapping_mul(FAR_APART));
    ((part * places as u128) >> 64) as usize
}

/// The ranges of bytes to copy, given how many of [`LOOKS`] runs wrote each page: the pages at least
/// half of them wrote, and the most written ones first when there are more than `most`.
fn choose(writers: &[u8], most: usize, page: usize) -> Arc<[Range<usize>]> {
    let mut pages: Vec<usize> = (0..writers.len())
        .filter(|n| writers[*n] >= LOOKS / 2)
        .collect();
    pages.sort_by_key(|n| Reverse(writers[*n]));
    pages.truncate(most);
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
    const MOST: usize = MOST_COPIED / PAGE;

    /// The chosen ranges, by the numbers of their first page and of the page after their last.
    fn by_page(ranges: &[Range<usize>]) -> Vec<(usize, usize)> {
        let by_page = |r: &Range<usize>| (r.start / PAGE, r.end / PAGE);
        ranges.iter().map(by_page).collect()
    }

    fn chosen(writers: &[u8]) -> Vec<(usize, usize)> {
        by_page(&choose(writers, MOST, PAGE))
    }

    #[test]
    fn the_pages_half_of_the_runs_wrote_are_chosen_and_neighbours_are_one_range() {
        let half = LOOKS / 2;
        let writers = [LOOKS, half, half - 1, 0, half, 1, LOOKS, LOOKS];
        assert_eq!(chosen(&writers), [(0, 2), (4, 5), (6, 8)]);
        assert_eq!(chosen(&[]), []);
    }

    #[test]
    fn no_more_pages_are_chosen_than_a_start_may_copy_and_the_most_written_come_first() {
        let mut writers = vec![LOOKS / 2; 2 * MOST];
        writers[7..7 + MOST].fill(LOOKS - 1);
        assert_eq!(chosen(&writers), [(7, 7 + MOST)]);
        writers.fill(LOOKS);
        assert_eq!(chosen(&writers), [(0, MOST)]);
    }

    /// Which of the next `starts` starts, all at `now`, are looked at, by their numbers among them.
    fn looks(first_writes: &FirstWrites, now: Instant, starts: u64) -> Vec<u64> {
        let mut known = first_writes.known();
        (0..starts)
            .filter(|_| known.is_one_to_look_at(now))
            .collect()
    }

    #[test]
    fn the_first_starts_are_looked_at_then_some_and_at_last_one_in_many() {
        let first_writes = FirstWrites::new(MOST_COPIED);
        let now = Instant::now();
        assert_eq!(looks(&first_writes, now, 8), [0, 1, 2, 3, 4, 5, 6, 7]);
        // The next one comes after 8 starts, the one after that 9 later, and so on.
        assert_eq!(looks(&first_writes, now, 34), [7, 16, 26]);
        looks(&first_writes, now, 10_000);
        let late = looks(&first_writes, now, 1_000);
        assert!(late.windows(2).all(|w| w[1] - w[0] == ONE_LOOK_IN));
        assert!(late.len() > 10);
    }

    #[test]
    fn no_look_begins_until_there_was_rest_from_the_last() {
        let first_writes = FirstWrites::new(MOST_COPIED);
        let now = Instant::now();
        looks(&first_writes, now, 8);
        // One that took a tenth of a second, as on a server with too many threads.
        let began = now.checked_sub(Duration::from_millis(100)).unwrap();
        first_writes.add(&[], PAGE, began);
        assert!(looks(&first_writes, now, 1_000).is_empty());
        assert!(looks(&first_writes, now + LONGEST_REST / 2, 1_000).is_empty());
        let rested = Instant::now() + LONGEST_REST;
        assert!(!looks(&first_writes, rested, 1_000).is_empty());
        // One that took no time is soon followed by another.
        first_writes.add(&[], PAGE, Instant::now());
        let soon = Instant::now() + Duration::from_millis(20);
        assert!(!looks(&first_writes, soon, 1_000).is_empty());
    }

    #[test]
    fn each_choice_is_made_from_the_looks_since_the_last_one() {
        let first_writes = FirstWrites::new(MOST_COPIED);
        for _ in 0..LOOKS {
            first_writes.add(&[1, 2], PAGE, Instant::now());
        }
        assert_eq!(by_page(&first_writes.known().chosen), [(1, 3)]);
        for _ in 0..LOOKS - 1 {
            first_writes.add(&[9], PAGE, Instant::now());
        }
        assert_eq!(by_page(&first_writes.known().chosen), [(1, 3)]);
        first_writes.add(&[9], PAGE, Instant::now());
        assert_eq!(by_page(&first_writes.known().chosen), [(9, 10)]);
    }

    #[test]
    fn starts_that_follow_one_another_begin_far_apart_and_all_places_are_used() {
        let places = 40;
        let begun: Vec<usize> = (0..200).map(|n| place_of(n, places)).collect();
        assert!(begun.iter().all(|at| *at < places));
        assert!((0..places).all(|at| begun.contains(&at)));
        assert!(begun.windows(2).all(|w| w[0].abs_diff(w[1]) >= places / 4));
        assert_eq!(place_of(7, 0), 0);
    }
}
