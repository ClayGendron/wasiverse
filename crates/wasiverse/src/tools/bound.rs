#![forbid(unsafe_code)]
//! The bounds of a tool call, the same for a blocking run and a run stepped by hand: whether the
//! call may start (the run's cancel, its timeout, and the calls left running), and how long its
//! caller may wait on it. A blocking run's gate and tool run on a thread of their own while the
//! run's thread waits beside them in slices; a call past its bound is answered and left running,
//! and a run or a session may leave at most four such calls running before its next call is
//! refused. The process counts the calls left running by every run and session in it, and while
//! sixty-four are running, every run's next call is refused the same way. Both counts are read
//! as a call starts and grow when one is left running, so a call already started when a count
//! is reached may still be left running, and the count can pass its bound by the calls in
//! flight. A function that panics is answered as an internal error and holds no slot.

use super::json::general;
use crate::error::Error;
use crate::internal::adjust_tool_threads;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::time::{Duration, Instant};
use wasiverse_core::step::CancelHandle as EngineCancel;

/// Calls one run may leave running before its next call is answered `timeout` at once.
const MAX_ABANDONED: usize = 4;
/// Calls every run and session of the process may leave running together before any run's next
/// call is answered `timeout` at once: sixteen runs' worth, so a burst passes and a host notices
/// long before it degrades.
const MAX_ABANDONED_IN_PROCESS: u64 = 64;
/// How long a call waits when nothing else bounds it.
const WAIT_CEILING: Duration = Duration::from_secs(3600);
/// A call ends this long before the run's timeout.
const DEADLINE_MARGIN: Duration = Duration::from_millis(20);
/// The waiting thread's slice.
const SLICE: Duration = Duration::from_millis(10);

/// The tool calls a run, or a session across its turns, answered without waiting for and that
/// have not ended yet. A caller that answers a call [`crate::Answer::Timeout`],
/// [`crate::Answer::Cancelled`], or ended and left running, says here when it does end. While
/// four are running, the next call is refused before its gate or its tool is asked. Each call is
/// counted in the process's count too, until it ends or nothing holds this count any more.
#[derive(Clone, Debug, Default)]
pub struct RunningCalls(Arc<Counted>);

/// The calls one run or session left running. What is still counted when the last holder lets
/// go leaves the process's count with it, so a caller that never says a call ended holds no
/// slot of the process's past its run.
#[derive(Debug, Default)]
struct Counted(AtomicUsize);

impl Drop for Counted {
    fn drop(&mut self) {
        let left = *self.0.get_mut();
        if left > 0 {
            process_stats().take_calls_left_running(left as u64);
        }
    }
}

fn process_stats() -> &'static wasiverse_core::process::AtomicStats {
    &wasiverse_core::process::process().stats
}

impl RunningCalls {
    /// The calls left running now.
    pub fn count(&self) -> usize {
        self.0.0.load(Ordering::Acquire)
    }

    /// Say that one call left running has ended.
    pub fn ended(&self) {
        // Take one away unless none is left, in a loop that holds on every toolchain the crate
        // builds with.
        let mut now = self.0.0.load(Ordering::Acquire);
        while now > 0 {
            match self
                .0
                .0
                .compare_exchange_weak(now, now - 1, Ordering::AcqRel, Ordering::Acquire)
            {
                Ok(_) => {
                    process_stats().take_calls_left_running(1);
                    return;
                }
                Err(seen) => now = seen,
            }
        }
    }

    pub(crate) fn left(&self) {
        self.0.0.fetch_add(1, Ordering::AcqRel);
        process_stats().add_call_left_running();
    }
}

/// The calls every run and session of the process left running that have not ended.
pub(crate) fn left_running_in_process() -> u64 {
    process_stats()
        .tool_calls_left_running
        .load(Ordering::Acquire)
}

/// What bounds a run's tool calls.
#[derive(Clone, Default)]
pub(crate) struct Bound {
    pub(crate) deadline_at: Option<Instant>,
    pub(crate) cancel: Option<EngineCancel>,
    pub(crate) running: RunningCalls,
}

/// How a bounded function came out.
pub(crate) enum Ran<T> {
    Done(Result<T, Error>),
    Interrupted { kind: &'static str, message: String },
}

/// A call's state, shared by the thread that runs it and the thread that waits.
#[derive(Default)]
struct Slot {
    done: bool,
    abandoned: bool,
}

/// Marks the call done when its thread ends, by return or by unwinding, and gives back the slot
/// of a call that was left running.
struct Finished {
    slot: Arc<Mutex<Slot>>,
    running: RunningCalls,
}

impl Drop for Finished {
    fn drop(&mut self) {
        let mut s = self.slot.lock().unwrap_or_else(|e| e.into_inner());
        s.done = true;
        if s.abandoned {
            self.running.ended();
        }
    }
}

/// One thread running a tool call, in the process's count until it is dropped.
struct CallThread;

impl CallThread {
    fn counted() -> CallThread {
        adjust_tool_threads(1);
        CallThread
    }
}

impl Drop for CallThread {
    fn drop(&mut self) {
        adjust_tool_threads(-1);
    }
}

/// `work`'s result, or an internal error when it panics. The panic's text stays on the host.
/// The payload is dropped here; a payload whose own drop panics would unwind from this call,
/// which on a call's own thread ends that thread and on the run's thread is the run's panic.
fn guarded<T>(work: impl FnOnce() -> Result<T, Error>) -> Result<T, Error> {
    catch_unwind(AssertUnwindSafe(work))
        .unwrap_or_else(|_| Err(crate::options::invalid("the function panicked")))
}

impl Bound {
    fn cancelled(&self) -> bool {
        self.cancel.as_ref().is_some_and(EngineCancel::is_cancelled)
    }

    fn deadline_near(&self) -> bool {
        self.deadline_at
            .is_some_and(|d| Instant::now() + DEADLINE_MARGIN >= d)
    }

    /// Why a call of the tool `name` may not start now: the kind and message it is answered with.
    pub(crate) fn refusal(&self, name: &str) -> Option<(&'static str, String)> {
        if self.cancelled() {
            return Some(("cancelled", format!("{name} was cancelled")));
        }
        if self.deadline_near() {
            let why = "the run's timeout is too near to start it";
            return Some(("timeout", format!("{name} timed out: {why}")));
        }
        if self.running.count() >= MAX_ABANDONED {
            let why = format!("{MAX_ABANDONED} earlier tool calls are still running");
            return Some(("timeout", format!("{name} timed out: {why}")));
        }
        if left_running_in_process() >= MAX_ABANDONED_IN_PROCESS {
            let why = format!(
                "{MAX_ABANDONED_IN_PROCESS} earlier tool calls are still running in this process"
            );
            return Some(("timeout", format!("{name} timed out: {why}")));
        }
        None
    }

    /// How long the caller may wait on a call whose tool allows `limit`: that, or the time to
    /// the run's timeout less the margin, whichever is sooner; `None` when nothing bounds it.
    pub(crate) fn wait_limit(&self, limit: Option<Duration>) -> Option<Duration> {
        let to_deadline = self
            .deadline_at
            .map(|d| d.saturating_duration_since(Instant::now() + DEADLINE_MARGIN));
        match (limit, to_deadline) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        }
    }

    /// Whether a call the caller stopped waiting on ran out of time at the run's timeout: the
    /// timeout is within the margin a caller is given before it.
    pub(crate) fn at_deadline(&self) -> bool {
        self.deadline_at
            .is_some_and(|d| Instant::now() + DEADLINE_MARGIN * 2 >= d)
    }

    /// Run `work`, a gate or the tool `name`, within the bounds; `limit` is the tool's own,
    /// counted from `from`, the call's start, or from now when that is `None`.
    pub(crate) fn run<T: Send + 'static>(
        &self,
        name: &str,
        limit: Option<Duration>,
        from: Option<Instant>,
        work: impl FnOnce() -> Result<T, Error> + Send + 'static,
    ) -> Ran<T> {
        if limit.is_none() && self.deadline_at.is_none() && self.cancel.is_none() {
            let _counted = CallThread::counted();
            return Ran::Done(guarded(work));
        }
        let ceiling = if self.deadline_at.is_none() {
            WAIT_CEILING
        } else {
            Duration::MAX
        };
        let from = from.unwrap_or_else(Instant::now);
        self.on_a_thread(name, limit.unwrap_or(ceiling), from, work)
    }

    fn on_a_thread<T: Send + 'static>(
        &self,
        name: &str,
        limit: Duration,
        from: Instant,
        work: impl FnOnce() -> Result<T, Error> + Send + 'static,
    ) -> Ran<T> {
        let slot = Arc::new(Mutex::new(Slot::default()));
        let (send, receive) = mpsc::channel();
        let finished = Finished {
            slot: Arc::clone(&slot),
            running: self.running.clone(),
        };
        let counted = CallThread::counted();
        let started = std::thread::Builder::new()
            .name(format!("wasiverse-tool-{name}"))
            .spawn(move || {
                let _counted = counted;
                let _finished = finished;
                let _ = send.send(guarded(work));
            });
        if let Err(e) = started {
            let message = format!("the tool's thread could not start: {e}");
            return Ran::Done(Err(crate::options::invalid(message)));
        }
        let until = from.checked_add(limit);
        loop {
            let mut pause = SLICE;
            if let Some(u) = until {
                pause = pause.min(u.saturating_duration_since(Instant::now()));
            }
            match receive.recv_timeout(pause) {
                Ok(result) => return Ran::Done(result),
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    let gone = "the tool's thread ended without an answer";
                    return Ran::Done(Err(crate::options::invalid(gone)));
                }
                Err(mpsc::RecvTimeoutError::Timeout) => {}
            }
            let Some((kind, message)) = self.ended(name, limit, until) else {
                continue;
            };
            if let Ok(result) = receive.try_recv() {
                return Ran::Done(result);
            }
            let mut s = slot.lock().unwrap_or_else(|e| e.into_inner());
            if !s.done {
                s.abandoned = true;
                self.running.left();
            }
            return Ran::Interrupted { kind, message };
        }
    }

    /// The kind and message of a call whose bound has passed, or `None` while it may go on.
    fn ended(
        &self,
        name: &str,
        limit: Duration,
        until: Option<Instant>,
    ) -> Option<(&'static str, String)> {
        if self.cancelled() {
            Some(("cancelled", format!("{name} was cancelled")))
        } else if self.deadline_near() {
            Some(("timeout", format!("{name} timed out at the run's timeout")))
        } else if until.is_some_and(|u| Instant::now() >= u) {
            let secs = general(limit.as_secs_f64());
            Some(("timeout", format!("{name} timed out after {secs} s")))
        } else {
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_panic_on_the_calls_thread_is_an_error_at_once_and_holds_no_slot() {
        let bound = Bound {
            deadline_at: Some(Instant::now() + Duration::from_secs(3600)),
            ..Bound::default()
        };
        let ran = bound.run(
            "boom",
            Some(Duration::from_secs(3600)),
            None,
            || -> Result<(), _> { panic!("a tool bug") },
        );
        assert!(matches!(ran, Ran::Done(Err(_))));
        assert_eq!(bound.running.count(), 0);
    }

    #[test]
    fn a_call_left_running_gives_its_slot_back_when_it_ends() {
        let bound = Bound {
            deadline_at: Some(Instant::now() + Duration::from_secs(3600)),
            ..Bound::default()
        };
        let (release, wait) = mpsc::channel::<()>();
        let ran = bound.run("slow", Some(Duration::from_millis(1)), None, move || {
            let _ = wait.recv();
            Ok(())
        });
        assert!(matches!(
            ran,
            Ran::Interrupted {
                kind: "timeout",
                ..
            }
        ));
        assert_eq!(bound.running.count(), 1);
        drop(release);
        while bound.running.count() != 0 {
            std::thread::yield_now();
        }
    }

    #[test]
    fn running_calls_never_count_below_nothing() {
        let running = RunningCalls::default();
        running.ended();
        assert_eq!(running.count(), 0);
    }
}
