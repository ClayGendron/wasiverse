#![deny(unsafe_code)]
//! The caller's Python code, where native code of the library calls it: a mount as a session
//! opens or closes, a snapshot's host function, and what hears of warnings and timed ends.
//!
//! Python 3.12 and older end a daemon thread by unwinding its stack from where it next takes
//! Python's lock, and an unwind that meets native code aborts the process. So every such call is
//! counted, from before the thread takes the lock until after it has let it go. Python's exit
//! lets no new one start and waits for the count to reach zero. No thread then has Python code
//! above native code.

use pyo3::prelude::*;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::thread::ThreadId;

static UNDER_WAY: AtomicI64 = AtomicI64::new(0);
static ENDED: AtomicBool = AtomicBool::new(false);
/// The thread Python's exit runs on, which goes on calling the caller's code.
static EXIT_THREAD: Mutex<Option<ThreadId>> = Mutex::new(None);

struct UnderWay;

impl UnderWay {
    /// Count a call from here on. Once the calls have ended, the thread is held here instead for
    /// as long as the process lives. The count comes first, so an exit that finds it at zero has
    /// let no call through.
    fn begin() -> Self {
        UNDER_WAY.fetch_add(1, Ordering::SeqCst);
        let under_way = Self;
        if ENDED.load(Ordering::SeqCst) && !on_the_exit_thread() {
            drop(under_way);
            loop {
                std::thread::park();
            }
        }
        under_way
    }
}

impl Drop for UnderWay {
    fn drop(&mut self) {
        UNDER_WAY.fetch_sub(1, Ordering::SeqCst);
    }
}

fn on_the_exit_thread() -> bool {
    let exit = match EXIT_THREAD.lock() {
        Ok(exit) => exit,
        Err(poisoned) => poisoned.into_inner(),
    };
    *exit == Some(std::thread::current().id())
}

/// Take Python's lock and call `f`.
pub(crate) fn call<T>(f: impl FnOnce(Python<'_>) -> T) -> T {
    let _under_way = UnderWay::begin();
    Python::attach(f)
}

/// As [`call`], from a thread that Python did not start. Nothing is called once Python is gone.
pub(crate) fn call_from_our_thread(f: impl FnOnce(Python<'_>)) {
    let _under_way = UnderWay::begin();
    let _ = Python::try_attach(f);
}

/// Let no call of the caller's code start from here on, but on this thread.
#[pyfunction]
pub(crate) fn native_end_callers_code() {
    let mut exit = match EXIT_THREAD.lock() {
        Ok(exit) => exit,
        Err(poisoned) => poisoned.into_inner(),
    };
    *exit = Some(std::thread::current().id());
    ENDED.store(true, Ordering::SeqCst);
}

/// Whether a thread is in the caller's code, or on its way in or out.
#[pyfunction]
pub(crate) fn native_callers_code_under_way() -> bool {
    UNDER_WAY.load(Ordering::SeqCst) > 0
}

/// Start the count again in a forked child, which has none of its parent's other threads.
#[pyfunction]
pub(crate) fn native_forget_callers_code() {
    UNDER_WAY.store(0, Ordering::SeqCst);
}
