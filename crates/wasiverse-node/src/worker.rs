#![deny(unsafe_code)]
//! Bounded dedicated Rust worker thread pool for non-blocking Node-API deferred Promise execution.
//!
//! Offloads guest CPU slices off Node's and Bun's libuv thread pools so many concurrent suspended
//! guests never starve I/O or deadlock on libuv's 2-to-4 thread default ceiling. Callers reserve
//! queue capacity via [`WorkerPool::reserve`] before creating a `JsDeferred` so submission after
//! deferred allocation is infallible and no ref'd Node-API handle can ever leak.
//!
//! A job runs in a place, one for each processor, and leaves it to the next once it has run for
//! long, as [`Places`] says. A job whose call is stopped needs no place at all.

use crate::places::Places;
use std::collections::VecDeque;
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};
use std::time::Instant;
use wasiverse::CancelHandle;

/// The most calls that wait at once for a worker to start them.
pub const WORKER_QUEUE_CAPACITY: usize = 256;

/// A job, and what stops the call it steps.
struct Job {
    cancel: CancelHandle,
    run: Box<dyn FnOnce() + Send + 'static>,
}

/// What a job is to the call it steps.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stage {
    /// It starts the call.
    Starts,
    /// The call is under way, and goes on after its caller answered it or its sleep ended. It
    /// goes ahead of the calls yet to start, and finds room however many of them wait. A call
    /// under way holds memory, and its time limit runs.
    GoesOn,
}

/// How many jobs of calls under way may go ahead in a row while a call waits to start. So
/// programs that call back without end, more of them than there are workers, do not keep every
/// other call from starting until their time is up.
const MOST_AHEAD: u32 = 16;

struct PoolInner {
    /// The jobs of calls yet to start.
    starting: VecDeque<Job>,
    /// The jobs of calls under way.
    going_on: VecDeque<Job>,
    /// The jobs whose calls are stopped. Each has little left to do, so it needs no place.
    stopped: VecDeque<Job>,
    /// How many of those under way went ahead in a row of a call that waits to start.
    went_ahead: u32,
    /// The room kept for jobs yet to be submitted, of calls yet to start and of all.
    reserved_starts: usize,
    reserved: usize,
    /// The places the jobs run in.
    places: Places,
    /// How many jobs of stopped calls run now, and the most that do at once.
    ending: usize,
    most_ending: usize,
    /// The most jobs that run at once when a call starts, those that left their places among
    /// them. A call under way waits for a place alone: its time limit runs, and it would be
    /// stopped behind programs that compute to the end of theirs.
    most: usize,
    /// How many threads are started for jobs yet to be submitted: one for each place.
    max_starters: usize,
    /// The threads there are, and those asleep.
    threads: usize,
    asleep: usize,
    /// Whether a sleeping thread wakes by itself once a job now running has run for long.
    watched: bool,
    shutting_down: bool,
    handles: Vec<JoinHandle<()>>,
}

/// A job a thread took, and how it runs.
enum Taken {
    InAPlace(Job),
    Ending(Job),
}

impl PoolInner {
    /// Give up or use the room kept for a job at `stage`.
    fn unreserve(&mut self, stage: Stage) {
        self.reserved = self.reserved.saturating_sub(1);
        if stage == Stage::Starts {
            self.reserved_starts = self.reserved_starts.saturating_sub(1);
        }
    }

    /// The jobs that wait for a place.
    fn queued(&self) -> usize {
        self.starting.len() + self.going_on.len()
    }

    /// Whether a job of a stopped call waits that may run now.
    fn one_may_end(&self) -> bool {
        !self.stopped.is_empty() && (self.ending < self.most_ending || self.shutting_down)
    }

    /// Whether a job waits that a free place would let run.
    fn one_wants_a_place(&self) -> bool {
        !self.going_on.is_empty() || self.one_may_start()
    }

    /// Whether a call waits that a free place would let start.
    fn one_may_start(&self) -> bool {
        !self.starting.is_empty() && (self.places.running() < self.most || self.shutting_down)
    }

    /// When the next of the jobs that run leaves its place, if a job waits for that.
    fn next_left(&self, now: Instant) -> Option<Instant> {
        let waits = self.one_wants_a_place() && self.places.free(now) == 0;
        waits.then(|| self.places.next_left(now)).flatten()
    }

    /// The next job a thread may run at `now`.
    fn next_job(&mut self, now: Instant) -> Option<Taken> {
        if self.one_may_end() {
            return self.stopped.pop_front().map(Taken::Ending);
        }
        if !self.shutting_down && self.places.free(now) == 0 {
            return None;
        }
        let one_may_start = self.one_may_start();
        if one_may_start && (self.went_ahead >= MOST_AHEAD || self.going_on.is_empty()) {
            self.went_ahead = 0;
            return self.starting.pop_front().map(Taken::InAPlace);
        }
        self.went_ahead = if one_may_start {
            self.went_ahead + 1
        } else {
            0
        };
        self.going_on.pop_front().map(Taken::InAPlace)
    }

    /// Put every job that waits and whose call is stopped with those that need no place.
    fn part_the_stopped(&mut self) {
        for line in [&mut self.going_on, &mut self.starting] {
            if line.iter().any(|job| job.cancel.is_cancelled()) {
                let (stopped, rest) = std::mem::take(line)
                    .into_iter()
                    .partition(|job| job.cancel.is_cancelled());
                *line = rest;
                let mut stopped: VecDeque<Job> = stopped;
                self.stopped.append(&mut stopped);
            }
        }
    }
}

/// What the threads of a pool share.
struct Shared {
    inner: Mutex<PoolInner>,
    wake: Condvar,
}

impl Shared {
    /// Start one more thread.
    fn add_thread(self: &Arc<Self>, inner: &mut PoolInner) -> Result<(), &'static str> {
        let shared = Arc::clone(self);
        let name = format!("wasiverse-napi-{}", inner.threads + 1);
        let handle = thread::Builder::new()
            .name(name)
            .spawn(move || work(&shared))
            .map_err(|_| "failed spawning worker thread")?;
        inner.threads += 1;
        inner.handles.retain(|handle| !handle.is_finished());
        inner.handles.push(handle);
        Ok(())
    }

    /// See that a thread takes the jobs that wait: now, when one may run, and otherwise once a
    /// job that runs leaves its place. A job that no thread can be started for waits for one of
    /// those there are.
    fn see_to_the_queue(self: &Arc<Self>, inner: &mut PoolInner) {
        if inner.queued() + inner.stopped.len() == 0 {
            return;
        }
        let now = Instant::now();
        let may_run =
            inner.one_may_end() || (inner.one_wants_a_place() && inner.places.free(now) > 0);
        let may_later = !inner.watched && inner.next_left(now).is_some();
        if !may_run && !may_later {
            return;
        }
        if inner.asleep > 0 {
            self.wake.notify_one();
            return;
        }
        // A thread neither asleep nor at work is about to look at the queue, and each that takes
        // a job sees to the rest.
        if inner.threads == inner.places.running() + inner.ending {
            let _ = self.add_thread(inner);
        }
    }
}

/// Reservation guaranteeing infallible job submission on a [`WorkerPool`].
pub struct QueueTicket {
    shared: Arc<Shared>,
    stage: Stage,
    committed: bool,
}

impl QueueTicket {
    /// Enqueue a closure into the already-reserved slot and wake a worker thread. It steps the
    /// call that `cancel` stops. Once it is stopped, before this or after, the job waits for no
    /// place.
    pub fn submit<F>(mut self, cancel: CancelHandle, job: F)
    where
        F: FnOnce() + Send + 'static,
    {
        if let Ok(mut inner) = self.shared.inner.lock() {
            inner.unreserve(self.stage);
            let run = Box::new(job);
            // A cancel sets its mark before it looks at the queue, so one of the two sees the
            // other.
            let line = match self.stage {
                _ if cancel.is_cancelled() => &mut inner.stopped,
                Stage::Starts => &mut inner.starting,
                Stage::GoesOn => &mut inner.going_on,
            };
            line.push_back(Job { cancel, run });
            self.committed = true;
            self.shared.see_to_the_queue(&mut inner);
        }
    }
}

impl Drop for QueueTicket {
    fn drop(&mut self) {
        if !self.committed
            && let Ok(mut inner) = self.shared.inner.lock()
        {
            inner.unreserve(self.stage);
        }
    }
}

/// Bounded on-demand worker thread pool with explicit clean shutdown.
pub struct WorkerPool {
    max_queue: usize,
    shared: Arc<Shared>,
}

impl WorkerPool {
    /// A pool with a place for each processor, from 2 to 16.
    pub fn new_default() -> Self {
        let places = std::thread::available_parallelism()
            .map(usize::from)
            .unwrap_or(4)
            .clamp(2, 16);
        Self::new(places, WORKER_QUEUE_CAPACITY)
    }

    pub fn new(places: usize, max_queue: usize) -> Self {
        let places = places.max(2);
        Self {
            max_queue: max_queue.max(1),
            shared: Arc::new(Shared {
                inner: Mutex::new(PoolInner {
                    starting: VecDeque::new(),
                    going_on: VecDeque::new(),
                    stopped: VecDeque::new(),
                    went_ahead: 0,
                    reserved_starts: 0,
                    reserved: 0,
                    places: Places::new(places),
                    ending: 0,
                    most_ending: places,
                    most: 2 * places,
                    max_starters: places,
                    threads: 0,
                    asleep: 0,
                    watched: false,
                    shutting_down: false,
                    handles: Vec::new(),
                }),
                wake: Condvar::new(),
            }),
        }
    }

    /// Reserve queue capacity and ensure a worker thread exists before allocating any JS deferred.
    pub fn reserve(&self, stage: Stage) -> Result<QueueTicket, &'static str> {
        let mut inner = self.lock()?;
        if inner.shutting_down {
            return Err("worker pool is shutting down");
        }
        if stage == Stage::Starts && inner.starting.len() + inner.reserved_starts >= self.max_queue
        {
            return Err("worker pool queue is full");
        }
        // A sleeping thread counts as asleep until it wakes, which may be after several jobs were
        // queued for it, so each job waiting, this one among them, is weighed against the
        // sleeping threads. A job no sleeping thread is left for starts one while the pool has
        // room, and never waits behind a long job that a free thread could have run beside.
        let waiting = inner.queued() + inner.reserved;
        if waiting >= inner.asleep
            && inner.threads < inner.max_starters
            && let Err(none) = self.shared.add_thread(&mut inner)
            && inner.threads == 0
        {
            return Err(none);
        }
        inner.reserved += 1;
        if stage == Stage::Starts {
            inner.reserved_starts += 1;
        }
        Ok(QueueTicket {
            shared: Arc::clone(&self.shared),
            stage,
            committed: false,
        })
    }

    /// Some calls were stopped. The jobs of theirs that wait run now, though every place is held,
    /// so each call is answered at once.
    pub fn calls_were_stopped(&self) {
        let Ok(mut inner) = self.lock() else {
            return;
        };
        inner.part_the_stopped();
        self.shared.see_to_the_queue(&mut inner);
    }

    fn lock(&self) -> Result<MutexGuard<'_, PoolInner>, &'static str> {
        self.shared
            .inner
            .lock()
            .map_err(|_| "worker pool lock poisoned")
    }

    /// Signal all worker threads to drain pending work and exit cleanly.
    pub fn shutdown(&self) {
        let handles = {
            let Ok(mut inner) = self.lock() else {
                return;
            };
            inner.shutting_down = true;
            self.shared.wake.notify_all();
            std::mem::take(&mut inner.handles)
        };
        for handle in handles {
            let _ = handle.join();
        }
    }
}

/// Run jobs until the pool shuts down, or until none waits and there are more threads than calls
/// that start may use.
fn work(shared: &Arc<Shared>) {
    crate::panics::keep_for_errors();
    let Ok(mut inner) = shared.inner.lock() else {
        return;
    };
    loop {
        let now = Instant::now();
        if let Some(taken) = inner.next_job(now) {
            let (job, place) = match taken {
                Taken::InAPlace(job) => (job, Some(inner.places.begin(now))),
                Taken::Ending(job) => {
                    inner.ending += 1;
                    (job, None)
                }
            };
            shared.see_to_the_queue(&mut inner);
            drop(inner);
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(job.run));
            let Ok(again) = shared.inner.lock() else {
                return;
            };
            inner = again;
            match place {
                Some(number) => inner.places.end(number),
                None => inner.ending -= 1,
            }
            continue;
        }
        let wake_at = match inner.watched {
            true => None,
            false => inner.next_left(now),
        };
        if inner.shutting_down || (wake_at.is_none() && inner.threads > inner.most) {
            inner.threads -= 1;
            return;
        }
        inner.asleep += 1;
        let woken = match wake_at {
            Some(at) => {
                inner.watched = true;
                shared
                    .wake
                    .wait_timeout(inner, at - now)
                    .map(|(mut inner, _)| {
                        inner.watched = false;
                        inner
                    })
                    .ok()
            }
            None => shared.wake.wait(inner).ok(),
        };
        let Some(woken) = woken else {
            return;
        };
        inner = woken;
        inner.asleep -= 1;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;
    use std::time::Duration;

    /// The pool's count of workers asleep and waiting for a job.
    fn idle(pool: &WorkerPool) -> usize {
        pool.lock().unwrap().asleep
    }

    /// Wait until `pool` has `n` workers asleep, so the next job is handed to one of them.
    fn wait_idle(pool: &WorkerPool, n: usize) {
        let start = Instant::now();
        while idle(pool) != n {
            assert!(
                start.elapsed() < Duration::from_secs(30),
                "no worker went to sleep"
            );
            thread::sleep(Duration::from_millis(5));
        }
    }

    /// A job is given a worker of its own while fewer than the pool's limit are busy, though a
    /// sleeping worker was counted as free and has not yet woken for the job before it. Two long
    /// jobs and a short one are asked for together, with one worker asleep: the short one ends
    /// while the long ones still run.
    #[test]
    fn a_short_job_beside_long_ones_gets_a_worker_while_one_is_free() {
        let pool = WorkerPool::new(4, 16);
        let (warm_tx, warm_rx) = mpsc::channel();
        pool.reserve(Stage::Starts)
            .unwrap()
            .submit(CancelHandle::new(), move || warm_tx.send(()).unwrap());
        warm_rx.recv_timeout(Duration::from_secs(30)).unwrap();
        wait_idle(&pool, 1);

        let (release_tx, release_rx) = mpsc::channel::<()>();
        let release_rx = Arc::new(Mutex::new(release_rx));
        let tickets: Vec<QueueTicket> = (0..3)
            .map(|_| pool.reserve(Stage::Starts).unwrap())
            .collect();
        let mut tickets = tickets.into_iter();
        for _ in 0..2 {
            let rx = Arc::clone(&release_rx);
            tickets
                .next()
                .unwrap()
                .submit(CancelHandle::new(), move || {
                    // A long job: it holds its worker until the test lets it go.
                    let _ = rx.lock().unwrap().recv_timeout(Duration::from_secs(60));
                });
        }
        let (short_tx, short_rx) = mpsc::channel();
        tickets
            .next()
            .unwrap()
            .submit(CancelHandle::new(), move || short_tx.send(()).unwrap());
        let ended = short_rx.recv_timeout(Duration::from_secs(20));
        drop(release_tx);
        pool.shutdown();
        assert!(ended.is_ok(), "the short job waited behind the long ones");
    }

    /// A pool with two places, where at most `most` jobs run at once.
    fn pool_with(most: usize, max_queue: usize) -> WorkerPool {
        let pool = WorkerPool::new(2, max_queue);
        pool.lock().unwrap().most = most;
        pool
    }

    /// What a held job waits on.
    type Held = Arc<Mutex<mpsc::Receiver<()>>>;

    /// Start `n` jobs on `pool` that run until the sender given is dropped, and wait until each
    /// has begun.
    fn hold(pool: &WorkerPool, n: usize) -> (mpsc::Sender<()>, Held) {
        let (release, held) = mpsc::channel::<()>();
        let held = Arc::new(Mutex::new(held));
        let (began_tx, began_rx) = mpsc::channel();
        for _ in 0..n {
            let (held, began) = (Arc::clone(&held), began_tx.clone());
            pool.reserve(Stage::Starts)
                .unwrap()
                .submit(CancelHandle::new(), move || {
                    began.send(()).unwrap();
                    let _ = held.lock().unwrap().recv_timeout(Duration::from_secs(60));
                });
        }
        for _ in 0..n {
            began_rx.recv_timeout(Duration::from_secs(30)).unwrap();
        }
        (release, held)
    }

    /// Jobs that run for long leave their places to those that wait, so a short one ends beside
    /// them.
    #[test]
    fn a_job_starts_though_long_ones_hold_every_place() {
        let pool = pool_with(4, 16);
        let release = hold(&pool, 3);
        let (tx, rx) = mpsc::channel();
        pool.reserve(Stage::Starts)
            .unwrap()
            .submit(CancelHandle::new(), move || tx.send(()).unwrap());
        let ended = rx.recv_timeout(Duration::from_secs(20));
        drop(release);
        pool.shutdown();
        assert!(ended.is_ok(), "the short job waited behind the long ones");
    }

    /// However long jobs run, only so many run at once.
    #[test]
    fn long_jobs_are_held_to_the_most_that_run_at_once() {
        let pool = pool_with(4, 16);
        let release = hold(&pool, 4);
        let (tx, rx) = mpsc::channel();
        pool.reserve(Stage::Starts)
            .unwrap()
            .submit(CancelHandle::new(), move || tx.send(()).unwrap());
        assert!(
            rx.recv_timeout(4 * Places::LONG).is_err(),
            "a fifth job ran"
        );
        drop(release);
        assert!(rx.recv_timeout(Duration::from_secs(30)).is_ok());
        pool.shutdown();
    }

    /// Short jobs run no more at once than the pool has places, however many wait.
    #[test]
    fn short_jobs_run_no_more_at_once_than_there_are_places() {
        let pool = pool_with(4, 64);
        let (at_once, most) = (Arc::new(Mutex::new(0)), Arc::new(Mutex::new(0)));
        let (tx, rx) = mpsc::channel();
        for _ in 0..40 {
            let (at_once, most, tx) = (Arc::clone(&at_once), Arc::clone(&most), tx.clone());
            pool.reserve(Stage::Starts)
                .unwrap()
                .submit(CancelHandle::new(), move || {
                    let began = Instant::now();
                    let now = {
                        let mut at_once = at_once.lock().unwrap();
                        *at_once += 1;
                        *at_once
                    };
                    thread::sleep(Duration::from_millis(2));
                    *at_once.lock().unwrap() -= 1;
                    let mut most = most.lock().unwrap();
                    *most = now.max(*most);
                    tx.send(began.elapsed()).unwrap();
                });
        }
        let took = (0..40).map(|_| rx.recv_timeout(Duration::from_secs(30)).unwrap());
        // A machine too busy to run them may hold one up for long, and it leaves its place then.
        let slow = took.max().unwrap() >= Places::LONG / 2;
        pool.shutdown();
        let most = *most.lock().unwrap();
        assert!(slow || most == 2, "{most} short jobs ran at once");
    }

    /// A call under way waits for a place alone, however many long programs run. Its time limit
    /// runs, and theirs may be longer.
    #[test]
    fn a_call_under_way_goes_on_beside_any_number_of_long_ones() {
        let pool = pool_with(2, 16);
        let release = hold(&pool, 2);
        let (tx, rx) = mpsc::channel();
        for stage in [Stage::Starts, Stage::GoesOn, Stage::GoesOn] {
            let (tx, held) = (tx.clone(), Arc::clone(&release.1));
            pool.reserve(stage)
                .unwrap()
                .submit(CancelHandle::new(), move || {
                    tx.send(stage).unwrap();
                    let _ = held.lock().unwrap().recv_timeout(Duration::from_secs(60));
                });
        }
        for _ in 0..2 {
            assert_eq!(
                rx.recv_timeout(Duration::from_secs(20)),
                Ok(Stage::GoesOn),
                "a call under way waited behind the long ones"
            );
        }
        assert!(
            rx.recv_timeout(4 * Places::LONG).is_err(),
            "a third call started"
        );
        drop(release);
        assert_eq!(rx.recv_timeout(Duration::from_secs(30)), Ok(Stage::Starts));
        // The threads that ran beside the rest end once no job waits.
        let start = Instant::now();
        while pool.lock().unwrap().threads > 2 {
            assert!(start.elapsed() < Duration::from_secs(30), "a thread stayed");
            thread::sleep(Duration::from_millis(5));
        }
        pool.shutdown();
    }

    /// The job of a stopped call runs at once, though every place is held, whether the call was
    /// stopped as the job waited or before it was queued. Those before it still wait.
    #[test]
    fn a_stopped_calls_job_waits_for_no_place() {
        let pool = pool_with(2, 16);
        let release = hold(&pool, 2);
        let (tx, rx) = mpsc::channel();
        let queue = |name: &'static str, cancel: &CancelHandle| {
            let tx = tx.clone();
            let ticket = pool.reserve(Stage::Starts).unwrap();
            ticket.submit(cancel.clone(), move || tx.send(name).unwrap());
        };
        let goes_on = CancelHandle::new();
        let stopped = CancelHandle::new();
        queue("first", &goes_on);
        queue("second", &stopped);
        queue("third", &goes_on);
        stopped.cancel();
        pool.calls_were_stopped();
        assert_eq!(rx.recv_timeout(Duration::from_secs(20)), Ok("second"));
        queue("stopped before", &stopped);
        assert_eq!(
            rx.recv_timeout(Duration::from_secs(20)),
            Ok("stopped before")
        );
        assert!(
            rx.recv_timeout(2 * Places::LONG).is_err(),
            "one not stopped ran"
        );
        drop(release);
        let rest: Vec<_> = (0..2)
            .map(|_| rx.recv_timeout(Duration::from_secs(30)).unwrap())
            .collect();
        pool.shutdown();
        assert!(rest.contains(&"first") && rest.contains(&"third"));
    }

    /// Many calls stopped together end no more at once than there are places, and all end.
    #[test]
    fn many_stopped_calls_are_all_answered() {
        let pool = pool_with(2, 64);
        let release = hold(&pool, 2);
        let (at_once, most) = (Arc::new(Mutex::new(0)), Arc::new(Mutex::new(0)));
        let (tx, rx) = mpsc::channel();
        let stopped = CancelHandle::new();
        for _ in 0..30 {
            let (at_once, most, tx) = (Arc::clone(&at_once), Arc::clone(&most), tx.clone());
            let ticket = pool.reserve(Stage::Starts).unwrap();
            ticket.submit(stopped.clone(), move || {
                let now = {
                    let mut at_once = at_once.lock().unwrap();
                    *at_once += 1;
                    *at_once
                };
                thread::sleep(Duration::from_millis(2));
                *at_once.lock().unwrap() -= 1;
                let mut most = most.lock().unwrap();
                *most = now.max(*most);
                tx.send(()).unwrap();
            });
        }
        stopped.cancel();
        pool.calls_were_stopped();
        for _ in 0..30 {
            rx.recv_timeout(Duration::from_secs(30)).unwrap();
        }
        drop(release);
        pool.shutdown();
        assert_eq!(*most.lock().unwrap(), 2);
    }

    /// Queue the jobs of `queued` while both workers of a pool are busy, and give the order one
    /// worker took them in.
    fn order_of(queued: &[(Stage, &'static str)], refused: Stage) -> Vec<&'static str> {
        let pool = pool_with(2, 3);
        let (busy_tx, busy_rx) = mpsc::channel::<()>();
        let busy_rx = Arc::new(Mutex::new(busy_rx));
        let (held_tx, held_rx) = mpsc::channel();
        for _ in 0..2 {
            let (rx, held) = (Arc::clone(&busy_rx), held_tx.clone());
            pool.reserve(Stage::Starts)
                .unwrap()
                .submit(CancelHandle::new(), move || {
                    held.send(()).unwrap();
                    let _ = rx.lock().unwrap().recv_timeout(Duration::from_secs(60));
                });
            held_rx.recv_timeout(Duration::from_secs(30)).unwrap();
        }
        let order = Arc::new(Mutex::new(Vec::new()));
        for &(stage, name) in queued {
            let order = Arc::clone(&order);
            let ticket = pool.reserve(stage).unwrap();
            ticket.submit(CancelHandle::new(), move || {
                order.lock().unwrap().push(name)
            });
        }
        assert!(pool.reserve(refused).is_err());
        // One worker alone takes what waits, so the order is the queue's.
        busy_tx.send(()).unwrap();
        let start = Instant::now();
        while order.lock().unwrap().len() < queued.len() {
            assert!(start.elapsed() < Duration::from_secs(30));
            thread::sleep(Duration::from_millis(5));
        }
        drop(busy_tx);
        pool.shutdown();
        let order = order.lock().unwrap();
        order.clone()
    }

    /// Calls under way go ahead of those yet to start, each kind in its own order, and find room
    /// when no more may start.
    #[test]
    fn a_call_under_way_goes_ahead_of_those_yet_to_start() {
        let queued = [
            (Stage::Starts, "start 1"),
            (Stage::Starts, "start 2"),
            (Stage::Starts, "start 3"),
            (Stage::GoesOn, "on 1"),
            (Stage::GoesOn, "on 2"),
        ];
        let order = order_of(&queued, Stage::Starts);
        assert_eq!(order, ["on 1", "on 2", "start 1", "start 2", "start 3"]);
    }

    /// Calls under way that never cease do not keep the others from starting.
    #[test]
    fn a_call_starts_though_others_go_on_without_end() {
        let ahead = MOST_AHEAD as usize;
        let mut queued = vec![(Stage::GoesOn, "on"); 2 * ahead + 5];
        queued.extend([(Stage::Starts, "start"); 3]);
        let order = order_of(&queued, Stage::Starts);
        let started = |name: &&str| *name == "start";
        let at: Vec<_> = (0..order.len()).filter(|n| started(&order[*n])).collect();
        assert_eq!(at, [ahead, 2 * ahead + 1, 2 * ahead + 7]);
    }
}
