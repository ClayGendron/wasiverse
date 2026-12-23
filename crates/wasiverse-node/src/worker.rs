#![deny(unsafe_code)]
//! Bounded dedicated Rust worker thread pool for non-blocking Node-API deferred Promise execution.
//!
//! Offloads guest CPU slices off Node's and Bun's libuv thread pools so many concurrent suspended
//! guests never starve I/O or deadlock on libuv's 2-to-4 thread default ceiling. Callers reserve
//! queue capacity via [`WorkerPool::reserve`] before creating a `JsDeferred` so submission after
//! deferred allocation is infallible and no ref'd Node-API handle can ever leak.

use std::collections::VecDeque;
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};

/// Maximum queued async step closures waiting for a worker thread.
pub const WORKER_QUEUE_CAPACITY: usize = 256;

type Job = Box<dyn FnOnce() + Send + 'static>;

struct PoolInner {
    queue: VecDeque<Job>,
    reserved: usize,
    active_workers: usize,
    idle_workers: usize,
    shutting_down: bool,
    handles: Vec<JoinHandle<()>>,
}

/// Reservation guaranteeing infallible job submission on a [`WorkerPool`].
pub struct QueueTicket {
    state: Arc<(Mutex<PoolInner>, Condvar)>,
    committed: bool,
}

impl QueueTicket {
    /// Enqueue a closure into the already-reserved slot and wake a worker thread.
    pub fn submit<F>(mut self, job: F)
    where
        F: FnOnce() + Send + 'static,
    {
        let (lock, cv) = &*self.state;
        if let Ok(mut inner) = lock.lock() {
            inner.reserved = inner.reserved.saturating_sub(1);
            inner.queue.push_back(Box::new(job));
            self.committed = true;
            cv.notify_one();
        }
    }
}

impl Drop for QueueTicket {
    fn drop(&mut self) {
        if !self.committed
            && let Ok(mut inner) = self.state.0.lock()
        {
            inner.reserved = inner.reserved.saturating_sub(1);
        }
    }
}

/// Bounded on-demand worker thread pool with explicit clean shutdown.
pub struct WorkerPool {
    max_workers: usize,
    max_queue: usize,
    state: Arc<(Mutex<PoolInner>, Condvar)>,
}

impl WorkerPool {
    /// Construct a new worker pool sized from `std::thread::available_parallelism().clamp(2, 16)`.
    pub fn new_default() -> Self {
        let max_workers = std::thread::available_parallelism()
            .map(usize::from)
            .unwrap_or(4)
            .clamp(2, 16);
        Self::new(max_workers, WORKER_QUEUE_CAPACITY)
    }

    pub fn new(max_workers: usize, max_queue: usize) -> Self {
        Self {
            max_workers: max_workers.max(2),
            max_queue: max_queue.max(1),
            state: Arc::new((
                Mutex::new(PoolInner {
                    queue: VecDeque::new(),
                    reserved: 0,
                    active_workers: 0,
                    idle_workers: 0,
                    shutting_down: false,
                    handles: Vec::new(),
                }),
                Condvar::new(),
            )),
        }
    }

    /// Reserve queue capacity and ensure a worker thread exists before allocating any JS deferred.
    pub fn reserve(&self) -> Result<QueueTicket, &'static str> {
        let (lock, _cv) = &*self.state;
        let mut inner = lock.lock().map_err(|_| "worker pool lock poisoned")?;
        if inner.shutting_down {
            return Err("worker pool is shutting down");
        }
        if inner.queue.len() + inner.reserved >= self.max_queue {
            return Err("worker pool queue is full");
        }
        // A sleeping worker counts as idle until it wakes, which may be after several jobs were
        // queued for it, so each job waiting, this one among them, is weighed against the
        // sleeping workers. A job no sleeping worker is left for starts one while the pool has
        // room, and never waits behind a long job that a free worker could have run beside.
        let waiting = inner.queue.len() + inner.reserved;
        if waiting >= inner.idle_workers && inner.active_workers < self.max_workers {
            let state = Arc::clone(&self.state);
            let idx = inner.active_workers + 1;
            let builder = thread::Builder::new().name(format!("wasiverse-napi-{idx}"));
            match builder.spawn(move || worker_loop(state)) {
                Ok(handle) => {
                    inner.active_workers += 1;
                    inner.handles.push(handle);
                }
                Err(_) => return Err("failed spawning worker thread"),
            }
        }
        inner.reserved += 1;
        Ok(QueueTicket {
            state: Arc::clone(&self.state),
            committed: false,
        })
    }

    /// Signal all worker threads to drain pending work and exit cleanly.
    pub fn shutdown(&self) {
        let (lock, cv) = &*self.state;
        let handles = {
            let Ok(mut inner) = lock.lock() else {
                return;
            };
            inner.shutting_down = true;
            cv.notify_all();
            std::mem::take(&mut inner.handles)
        };
        for handle in handles {
            let _ = handle.join();
        }
    }
}

fn worker_loop(state: Arc<(Mutex<PoolInner>, Condvar)>) {
    crate::panics::keep_for_errors();
    let (lock, cv) = &*state;
    loop {
        let job = {
            let Ok(mut inner) = lock.lock() else {
                return;
            };
            while inner.queue.is_empty() && !inner.shutting_down {
                inner.idle_workers += 1;
                let Ok(guard) = cv.wait(inner) else {
                    return;
                };
                inner = guard;
                inner.idle_workers = inner.idle_workers.saturating_sub(1);
            }
            if let Some(j) = inner.queue.pop_front() {
                j
            } else {
                inner.active_workers = inner.active_workers.saturating_sub(1);
                return;
            }
        };
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(job));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;
    use std::time::{Duration, Instant};

    /// The pool's count of workers asleep and waiting for a job.
    fn idle(pool: &WorkerPool) -> usize {
        pool.state.0.lock().unwrap().idle_workers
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
        pool.reserve()
            .unwrap()
            .submit(move || warm_tx.send(()).unwrap());
        warm_rx.recv_timeout(Duration::from_secs(30)).unwrap();
        wait_idle(&pool, 1);

        let (release_tx, release_rx) = mpsc::channel::<()>();
        let release_rx = Arc::new(Mutex::new(release_rx));
        let tickets: Vec<QueueTicket> = (0..3).map(|_| pool.reserve().unwrap()).collect();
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
}
