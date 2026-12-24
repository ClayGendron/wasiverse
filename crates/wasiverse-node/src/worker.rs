#![deny(unsafe_code)]
//! Bounded dedicated Rust worker thread pool for non-blocking Node-API deferred Promise execution.
//!
//! Offloads guest CPU slices off Node's and Bun's libuv thread pools so many concurrent suspended
//! guests never starve I/O or deadlock on libuv's 2-to-4 thread default ceiling. Callers reserve
//! queue capacity via [`WorkerPool::reserve`] before creating a `JsDeferred` so submission after
//! deferred allocation is infallible and no ref'd Node-API handle can ever leak.
//!
//! A job runs in a place, one for each processor, and leaves it to the next once it has run for
//! long, as [`Places`] says. A job whose call is stopped while it waits needs no place at all.

use crate::places::Places;
use std::collections::VecDeque;
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};
use std::time::Instant;

/// The most calls that wait at once for a worker to start them.
pub const WORKER_QUEUE_CAPACITY: usize = 256;

/// A job and the number it waits under.
struct Job {
    number: u64,
    run: Box<dyn FnOnce() + Send + 'static>,
}

/// What a job is to the call it steps.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stage {
    /// It starts the call.
    Starts,
    /// The call is under way, and goes on after its caller answered it. It goes ahead of the
    /// calls yet to start, and finds room however many of them wait. A call under way holds
    /// memory, and a new one would only make it hold it for longer.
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
    /// The jobs whose calls were stopped as they waited. Each has little left to do, so it needs
    /// no place.
    stopped: VecDeque<Job>,
    /// How many of those in a row went ahead of a call that waits to start.
    went_ahead: u32,
    /// The places kept for jobs yet to be submitted, of calls yet to start and of all.
    reserved_starts: usize,
    reserved: usize,
    next_number: u64,
    /// The places the jobs run in.
    places: Places,
    /// The most jobs that run at once, those that left their places among them.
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

impl PoolInner {
    /// Give up or use the place kept for a job at `stage`.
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

    /// How many jobs may start at `now`, beside those that run.
    fn free(&self, now: Instant) -> usize {
        let more = self.most.saturating_sub(self.places.running());
        self.places.free(now).min(more)
    }

    /// When the next of the jobs that run leaves its place, if one more may run then.
    fn next_left(&self, now: Instant) -> Option<Instant> {
        let one_more = self.places.running() < self.most;
        one_more.then(|| self.places.next_left(now)).flatten()
    }

    /// The next job a thread may run at `now`.
    fn next_job(&mut self, now: Instant) -> Option<Job> {
        if let Some(job) = self.stopped.pop_front() {
            return Some(job);
        }
        if !self.shutting_down && self.free(now) == 0 {
            return None;
        }
        let one_waits = !self.starting.is_empty();
        if one_waits && (self.went_ahead >= MOST_AHEAD || self.going_on.is_empty()) {
            self.went_ahead = 0;
            return self.starting.pop_front();
        }
        self.went_ahead = if one_waits { self.went_ahead + 1 } else { 0 };
        self.going_on.pop_front()
    }

    /// Take the job numbered `number` out of the line it waits in.
    fn take(&mut self, number: u64) -> Option<Job> {
        [&mut self.starting, &mut self.going_on]
            .into_iter()
            .find_map(|line| {
                let at = line.iter().position(|job| job.number == number)?;
                line.remove(at)
            })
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
        inner.handles.push(handle);
        Ok(())
    }

    /// See that a thread takes the jobs that wait: now, when one may run, and otherwise once a
    /// job that runs leaves its place. A job that no thread can be started for waits for one of
    /// those there are.
    fn see_to_the_queue(self: &Arc<Self>, inner: &mut PoolInner) {
        let now = Instant::now();
        let stopped = !inner.stopped.is_empty();
        let may_run = stopped || (inner.queued() > 0 && inner.free(now) > 0);
        let may_later = inner.queued() > 0 && !inner.watched && inner.next_left(now).is_some();
        if !may_run && !may_later {
            return;
        }
        if inner.asleep > 0 {
            self.wake.notify_one();
            return;
        }
        // A thread neither asleep nor at work is about to look at the queue, and each that takes
        // a job sees to the rest.
        let all_at_work = inner.threads == inner.places.running();
        // One thread more than run jobs answers stopped calls while every other is held.
        if all_at_work && inner.threads < inner.most + usize::from(stopped) {
            let _ = self.add_thread(inner);
        }
    }
}

/// Reservation guaranteeing infallible job submission on a [`WorkerPool`].
pub struct QueueTicket {
    shared: Arc<Shared>,
    stage: Stage,
    number: u64,
    committed: bool,
}

impl QueueTicket {
    /// The number the job waits under, for [`WorkerPool::stopped`].
    pub fn number(&self) -> u64 {
        self.number
    }

    /// Enqueue a closure into the already-reserved slot and wake a worker thread.
    pub fn submit<F>(mut self, job: F)
    where
        F: FnOnce() + Send + 'static,
    {
        if let Ok(mut inner) = self.shared.inner.lock() {
            inner.unreserve(self.stage);
            let job = Job {
                number: self.number,
                run: Box::new(job),
            };
            match self.stage {
                Stage::Starts => inner.starting.push_back(job),
                Stage::GoesOn => inner.going_on.push_back(job),
            }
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
    /// A pool with a place for each processor, from 2 to 16, and as many again for jobs that run
    /// for long.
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
                    next_number: 1,
                    places: Places::new(places),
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
        if waiting >= inner.asleep && inner.threads < inner.max_starters {
            self.shared.add_thread(&mut inner)?;
        }
        inner.reserved += 1;
        if stage == Stage::Starts {
            inner.reserved_starts += 1;
        }
        let number = inner.next_number;
        inner.next_number += 1;
        Ok(QueueTicket {
            shared: Arc::clone(&self.shared),
            stage,
            number,
            committed: false,
        })
    }

    /// The call of the job numbered `number` is stopped. If the job still waits, a thread takes
    /// it now, though every place is held, so the call is answered at once.
    pub fn stopped(&self, number: u64) {
        let Ok(mut inner) = self.lock() else {
            return;
        };
        if let Some(job) = inner.take(number) {
            inner.stopped.push_back(job);
            self.shared.see_to_the_queue(&mut inner);
        }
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

/// Run jobs until the pool shuts down.
fn work(shared: &Arc<Shared>) {
    crate::panics::keep_for_errors();
    let Ok(mut inner) = shared.inner.lock() else {
        return;
    };
    loop {
        let now = Instant::now();
        if let Some(job) = inner.next_job(now) {
            let number = inner.places.begin(now);
            shared.see_to_the_queue(&mut inner);
            drop(inner);
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(job.run));
            let Ok(again) = shared.inner.lock() else {
                return;
            };
            inner = again;
            inner.places.end(number);
            continue;
        }
        if inner.shutting_down {
            inner.threads -= 1;
            return;
        }
        let wake_at = (inner.queued() > 0 && !inner.watched)
            .then(|| inner.next_left(now))
            .flatten();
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
            .submit(move || warm_tx.send(()).unwrap());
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
            tickets.next().unwrap().submit(move || {
                // A long job: it holds its worker until the test lets it go.
                let _ = rx.lock().unwrap().recv_timeout(Duration::from_secs(60));
            });
        }
        let (short_tx, short_rx) = mpsc::channel();
        tickets
            .next()
            .unwrap()
            .submit(move || short_tx.send(()).unwrap());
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

    /// Start `n` jobs on `pool` that run until the sender given is dropped, and wait until each
    /// has begun.
    fn hold(pool: &WorkerPool, n: usize) -> mpsc::Sender<()> {
        let (release, held) = mpsc::channel::<()>();
        let held = Arc::new(Mutex::new(held));
        let (began_tx, began_rx) = mpsc::channel();
        for _ in 0..n {
            let (held, began) = (Arc::clone(&held), began_tx.clone());
            pool.reserve(Stage::Starts).unwrap().submit(move || {
                began.send(()).unwrap();
                let _ = held.lock().unwrap().recv_timeout(Duration::from_secs(60));
            });
        }
        for _ in 0..n {
            began_rx.recv_timeout(Duration::from_secs(30)).unwrap();
        }
        release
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
            .submit(move || tx.send(()).unwrap());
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
            .submit(move || tx.send(()).unwrap());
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
            pool.reserve(Stage::Starts).unwrap().submit(move || {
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

    /// The job of a call stopped as it waits runs at once, though every place is held, and those
    /// before it still wait.
    #[test]
    fn a_stopped_calls_job_waits_for_no_place() {
        let pool = pool_with(2, 16);
        let release = hold(&pool, 2);
        let (tx, rx) = mpsc::channel();
        let numbers: Vec<u64> = ["first", "second", "third"]
            .into_iter()
            .map(|name| {
                let (ticket, tx) = (pool.reserve(Stage::Starts).unwrap(), tx.clone());
                let number = ticket.number();
                ticket.submit(move || tx.send(name).unwrap());
                number
            })
            .collect();
        pool.stopped(numbers[1]);
        assert_eq!(rx.recv_timeout(Duration::from_secs(20)), Ok("second"));
        assert!(
            rx.recv_timeout(2 * Places::LONG).is_err(),
            "one not stopped ran"
        );
        // A job that ran, or that no one queued, is not there to be taken.
        pool.stopped(numbers[1]);
        pool.stopped(0);
        drop(release);
        let rest: Vec<_> = (0..2)
            .map(|_| rx.recv_timeout(Duration::from_secs(30)).unwrap())
            .collect();
        pool.shutdown();
        assert!(rest.contains(&"first") && rest.contains(&"third"));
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
            pool.reserve(Stage::Starts).unwrap().submit(move || {
                held.send(()).unwrap();
                let _ = rx.lock().unwrap().recv_timeout(Duration::from_secs(60));
            });
            held_rx.recv_timeout(Duration::from_secs(30)).unwrap();
        }
        let order = Arc::new(Mutex::new(Vec::new()));
        for &(stage, name) in queued {
            let order = Arc::clone(&order);
            let ticket = pool.reserve(stage).unwrap();
            ticket.submit(move || order.lock().unwrap().push(name));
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
