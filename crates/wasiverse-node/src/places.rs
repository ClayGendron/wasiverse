#![forbid(unsafe_code)]
//! How many programs the workers run at once.
//!
//! More programs at once than processors finish no more work, and each holds memory. So a program
//! runs in a place, and there is one for each processor. But a program that computes to its time
//! limit would keep the short ones behind it waiting, and a few such programs would hold every
//! place. So one that has run for [`Places::LONG`] leaves its place to the next and goes on
//! beside it, and the system shares the processors among them.

use std::time::{Duration, Instant};

/// The programs that run now, and how many may start beside them.
pub struct Places {
    places: usize,
    /// The number of each program that runs, and when it began.
    running: Vec<(u64, Instant)>,
    next_number: u64,
}

impl Places {
    /// How long a program runs before it leaves its place to the next. Most end within it.
    pub const LONG: Duration = Duration::from_millis(20);

    /// `places` places, at least one, and no program yet.
    pub fn new(places: usize) -> Self {
        Self {
            places: places.max(1),
            running: Vec::new(),
            next_number: 0,
        }
    }

    /// How many programs run, those that left their places among them.
    pub fn running(&self) -> usize {
        self.running.len()
    }

    /// How many places are free at `now`.
    pub fn free(&self, now: Instant) -> usize {
        let holds = |(_, began): &&(u64, Instant)| now.duration_since(*began) < Self::LONG;
        let held = self.running.iter().filter(holds).count();
        self.places.saturating_sub(held)
    }

    /// When the next program leaves its place, however long it runs, or `None` when none holds
    /// one at `now`.
    pub fn next_left(&self, now: Instant) -> Option<Instant> {
        let ends = self.running.iter().map(|(_, began)| *began + Self::LONG);
        ends.filter(|end| *end > now).min()
    }

    /// A program begins at `now`. The answer is the number to end it with.
    pub fn begin(&mut self, now: Instant) -> u64 {
        self.next_number += 1;
        self.running.push((self.next_number, now));
        self.next_number
    }

    /// The program numbered `number` ended.
    pub fn end(&mut self, number: u64) {
        self.running.retain(|(running, _)| *running != number);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_program_leaves_its_place_once_it_has_run_for_long() {
        let mut places = Places::new(2);
        let now = Instant::now();
        let later = now + Places::LONG / 2;
        assert_eq!((places.free(now), places.next_left(now)), (2, None));
        let first = places.begin(now);
        let second = places.begin(later);
        assert_ne!(first, second);
        assert_eq!(places.free(later), 0);
        assert_eq!(places.next_left(later), Some(now + Places::LONG));
        let long = now + Places::LONG;
        assert_eq!((places.free(long), places.running()), (1, 2));
        assert_eq!(places.next_left(long), Some(later + Places::LONG));
        // The end of one that left its place frees no other.
        places.end(first);
        assert_eq!((places.free(long), places.running()), (1, 1));
        places.end(second);
        assert_eq!((places.free(long), places.next_left(long)), (2, None));
    }
}
