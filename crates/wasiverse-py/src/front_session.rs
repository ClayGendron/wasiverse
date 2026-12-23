#![deny(unsafe_code)]
//! A session of the front door, bound for Python. A turn is stepped with Python's lock released,
//! as a run is; the file operations that come while the session opens or closes go to a Python
//! callable, which takes the lock only for that call.

use crate::callers_code;
use crate::convert::{file_record_to_py, host_request_to_py, parse_fs_reply};
use crate::front::{
    error_to_py, get, named, named_seconds, next_to_py, output_keep, run_options, shared,
};
use crate::snapshot::NativeSnapshot;
use pyo3::exceptions::{PyException, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::PyDict;
use std::panic::AssertUnwindSafe;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use wasiverse::internal::CallerLeft;
use wasiverse::{
    Answer, CancelHandle, Errno, FsError, FsReply, FsRequest, HandleFileProvider, OnOutput,
    Session, SessionOptions, TurnOptions,
};

/// A mount Python serves, asked directly while a session opens or closes. A turn hands each of
/// its file operations to Python as an event instead.
struct PythonMount {
    serve: Option<Py<PyAny>>,
}

impl HandleFileProvider for PythonMount {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let Some(serve) = &self.serve else {
            return Err(FsError::errno(Errno::NoSys));
        };
        let closes = matches!(request, FsRequest::Close { .. });
        let served = callers_code::call(|py| -> PyResult<Result<FsReply, FsError>> {
            let req = host_request_to_py(py, request)?;
            let req = req.bind(py).cast::<PyDict>()?;
            let mut reply = serve.call1(py, (req,));
            let mut first = None;
            // An exception that came before the mount was asked to close the file is a signal's
            // handler's, so the mount is asked again. The tries are bounded, for one that raises
            // each time.
            for _ in 0..2 {
                match reply {
                    Err(e) if closes && !req.contains("asked")? => {
                        first = first.or(Some(e));
                        reply = serve.call1(py, (req,));
                    }
                    _ => break,
                }
            }
            for e in first.iter().chain(reply.as_ref().err()) {
                leave_by_an_interrupt(py, e);
            }
            parse_fs_reply(reply?.bind(py).cast::<PyDict>()?)
        });
        served.unwrap_or_else(|_| Err(FsError::errno(Errno::Io)))
    }
}

/// Unwind with `e` when it is an exception that ends a program, such as `KeyboardInterrupt`, and
/// not an error of the provider's. What is under way lets its files go on the way up, and
/// [`unless_left`] raises it again.
fn leave_by_an_interrupt(py: Python<'_>, e: &PyErr) {
    if !e.is_instance_of::<PyException>(py) {
        std::panic::resume_unwind(Box::new(CallerLeft(Box::new(e.clone_ref(py)))));
    }
}

/// Call `f`, and give the exception that [`leave_by_an_interrupt`] unwound with, if one did.
pub(crate) fn unless_left<T>(f: impl FnOnce() -> T) -> PyResult<T> {
    std::panic::catch_unwind(AssertUnwindSafe(f)).map_err(|payload| {
        match payload
            .downcast::<CallerLeft>()
            .map(|left| left.0.downcast::<PyErr>())
        {
            Ok(Ok(e)) => *e,
            Ok(Err(other)) | Err(other) => std::panic::resume_unwind(other),
        }
    })
}

/// The front door's session options from the dict Python's layer builds of its checked
/// arguments: the front door's own, with what the caller named in their place.
pub(crate) fn session_options(
    d: &Bound<'_, PyDict>,
    serve: Option<Py<PyAny>>,
) -> PyResult<SessionOptions> {
    let own = SessionOptions::default();
    let shared = shared(d, Arc::new(PythonMount { serve }))?;
    let mut opts = SessionOptions::default();
    opts.env = shared.env;
    opts.grants = shared.grants;
    opts.mounts = shared.mounts;
    opts.root = shared.root;
    opts.cwd = shared.cwd;
    opts.import_path = shared.import_path;
    opts.local_imports = shared.local_imports;
    opts.results = shared.results;
    opts.max_memory_bytes = named(d, "max_memory_bytes", own.max_memory_bytes)?;
    // One option limits each turn and the making of a snapshot alike. Left out, each has its
    // own default.
    if let Some(timeout) = timeout_named(d)? {
        opts.timeout = timeout;
        opts.snapshot_timeout = timeout;
    }
    opts.max_fuel = named(d, "max_fuel", own.max_fuel)?;
    opts.max_output_bytes = named(d, "max_output_bytes", own.max_output_bytes)?;
    opts.max_file_calls = named(d, "max_file_calls", own.max_file_calls)?;
    opts.max_open_files = named(d, "max_open_files", own.max_open_files)?;
    opts.max_host_call_bytes = named(d, "max_host_call_bytes", own.max_host_call_bytes)?;
    opts.max_staged_bytes = named(d, "max_staged_bytes", own.max_staged_bytes)?;
    opts.on_host_call = shared.host;
    opts.tools = shared.tools;
    opts.gate = shared.gate;
    opts.max_tool_requests = named(d, "max_tool_requests", own.max_tool_requests)?;
    opts.max_tool_request_bytes = named(d, "max_tool_request_bytes", own.max_tool_request_bytes)?;
    opts.determinism = shared.determinism;
    opts.idle_timeout = named_seconds(d, "idle_timeout_s", own.idle_timeout)?;
    opts.lifetime = named_seconds(d, "lifetime_s", own.lifetime)?;
    opts.shutdown_timeout =
        crate::front::get_seconds(d, "shutdown_timeout_s")?.unwrap_or(own.shutdown_timeout);
    opts.snapshot = shared.snapshot;
    Ok(opts)
}

/// Write the limits a run's and a session's options hold alike into a dict, under the names
/// Python sends them by.
macro_rules! limits_into {
    ($out:ident, $opts:ident, $deadline:expr) => {
        $out.set_item("max_memory_bytes", $opts.max_memory_bytes)?;
        $out.set_item("timeout_s", $deadline.map(|d| d.as_secs_f64()))?;
        $out.set_item("max_fuel", $opts.max_fuel)?;
        $out.set_item("max_output_bytes", $opts.max_output_bytes)?;
        $out.set_item("max_file_calls", $opts.max_file_calls)?;
        $out.set_item("max_open_files", $opts.max_open_files)?;
        $out.set_item("max_host_call_bytes", $opts.max_host_call_bytes)?;
        $out.set_item("max_staged_bytes", $opts.max_staged_bytes)?;
        $out.set_item("max_tool_requests", $opts.max_tool_requests)?;
        $out.set_item("max_tool_request_bytes", $opts.max_tool_request_bytes)?;
    };
}

/// The limits the front door is handed for a run, or with `session` for a session, whose caller
/// named the ones in `options`: read back from the options this binding builds, so a check can
/// hold that an omitted limit is the front door's own, that `None` lifts it and a value sets it.
/// With `snapshot`, the deadline is the one making a snapshot from a session's options has.
#[pyfunction]
#[pyo3(signature = (options, session=false, snapshot=false))]
pub(crate) fn native_settled_limits<'py>(
    py: Python<'py>,
    options: &Bound<'py, PyDict>,
    session: bool,
    snapshot: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    if session || snapshot {
        let opts = session_options(options, None)?;
        let deadline = if snapshot {
            opts.snapshot_timeout
        } else {
            opts.timeout
        };
        limits_into!(out, opts, deadline);
        out.set_item("idle_timeout_s", opts.idle_timeout.map(|d| d.as_secs_f64()))?;
        out.set_item("lifetime_s", opts.lifetime.map(|d| d.as_secs_f64()))?;
        out.set_item("shutdown_timeout_s", opts.shutdown_timeout.as_secs_f64())?;
    } else {
        let opts = run_options(options, Arc::new(PythonMount { serve: None }))?;
        limits_into!(out, opts, opts.timeout);
    }
    Ok(out)
}

/// A timeout as the caller left it, for a session or a turn: a key the dict lacks names none,
/// `None` lifts it, and a value sets it.
fn timeout_named(d: &Bound<'_, PyDict>) -> PyResult<Option<Option<std::time::Duration>>> {
    Ok(match turn_limit::<f64>(d, "timeout_s")? {
        Some(Some(secs)) => Some(Some(crate::front::seconds_of("timeout_s", secs)?)),
        Some(None) => Some(None),
        None => None,
    })
}

/// A turn's own limit as the caller left it: a key the dict lacks is the session's, `None`
/// lifts the limit for this turn, and a value sets it.
fn turn_limit<'py, T: FromPyObjectOwned<'py>>(
    d: &Bound<'py, PyDict>,
    key: &str,
) -> PyResult<Option<Option<T>>> {
    match d.get_item(key)? {
        None => Ok(None),
        Some(v) if v.is_none() => Ok(Some(None)),
        Some(v) => v.extract().map(|v| Some(Some(v))).map_err(Into::into),
    }
}

/// One turn's options: its input, and the limits its caller named. The front door settles each
/// of the others from the session's.
fn turn_options(d: &Bound<'_, PyDict>, cancel: CancelHandle) -> PyResult<TurnOptions> {
    let mut turn = TurnOptions::default();
    turn.stdin = get(d, "stdin")?.unwrap_or_default();
    turn.timeout = timeout_named(d)?;
    turn.max_fuel = turn_limit(d, "max_fuel")?;
    turn.max_output_bytes = turn_limit(d, "max_output_bytes")?;
    turn.output_keep = output_keep(d)?;
    turn.on_output = get::<bool>(d, "stream")?
        .unwrap_or(false)
        .then(|| OnOutput::new(|_| {}));
    turn.cancel = Some(cancel);
    Ok(turn)
}

/// A session of a catalog program. The front door's session is shared between threads and
/// answers every call at once while another thread works in it, so a turn on one thread and a
/// question on another cannot hold each other up. Every call into it, a read included, is made
/// with Python's lock released, so the caller's code a shutdown runs can always take that lock.
/// The binding keeps no lock of its own over the session and no copy of its state: what the
/// session is doing, and when it ends, is the front door's to say.
#[pyclass(name = "NativeDoorSession", module = "wasiverse._native", frozen)]
pub struct NativeDoorSession {
    private_root: Option<String>,
    session: Arc<Session>,
    /// Set once a forked child let go of its copy of the session; every call is refused then.
    forgotten: AtomicBool,
    running: wasiverse::tools::RunningCalls,
    turn_cancel: Mutex<Option<CancelHandle>>,
    /// The process that opened the session.
    made_in: u32,
}

impl Drop for NativeDoorSession {
    /// A forked child never ends its parent's session. Ending one takes the session's lock,
    /// which a thread of the parent may have held at the fork, and runs the program's shutdown
    /// in the wrong process. The child keeps its copy for its whole life instead.
    fn drop(&mut self) {
        if std::process::id() != self.made_in && !*self.forgotten.get_mut() {
            std::mem::forget(Arc::clone(&self.session));
        }
    }
}

impl NativeDoorSession {
    pub(crate) fn new(session: Session) -> Self {
        Self {
            private_root: session
                .private_root()
                .map(|p| p.to_string_lossy().into_owned()),
            running: session.running_calls(),
            session: Arc::new(session),
            forgotten: AtomicBool::new(false),
            turn_cancel: Mutex::new(None),
            made_in: std::process::id(),
        }
    }

    /// The session, or `None` in a forked child and once one let go of it. A child never
    /// reaches into its parent's session: the session's lock may have been held by a thread of
    /// the parent at the fork, and that thread is not in the child to release it.
    fn session(&self) -> Option<&Arc<Session>> {
        if self.forgotten.load(Ordering::Acquire) || std::process::id() != self.made_in {
            return None;
        }
        Some(&self.session)
    }

    /// Call `f` on the session with Python's lock released.
    fn with<T: Send>(
        &self,
        py: Python<'_>,
        f: impl FnOnce(&Session) -> Result<T, wasiverse::Error> + Send,
    ) -> PyResult<T> {
        if !self.forgotten.load(Ordering::Acquire) && std::process::id() != self.made_in {
            return Err(error_to_py(wasiverse::internal::fork_refusal()));
        }
        let session = self
            .session()
            .ok_or_else(|| PyRuntimeError::new_err("the session is gone"))?;
        py.detach(|| unless_left(|| f(session)))?
            .map_err(error_to_py)
    }

    /// Read the session with Python's lock released; `None` once a forked child let go of it.
    fn read<T: Send>(
        &self,
        py: Python<'_>,
        f: impl FnOnce(&Session) -> Option<T> + Send,
    ) -> Option<T> {
        let session = self.session()?;
        py.detach(|| f(session))
    }
}

#[pymethods]
impl NativeDoorSession {
    /// Begin a turn that runs `code`, to step as a run is stepped.
    fn start(&self, py: Python<'_>, code: String, options: &Bound<'_, PyDict>) -> PyResult<()> {
        let cancel = CancelHandle::default();
        let opts = turn_options(options, cancel.clone())?;
        self.with(py, move |s| s.start(&code, opts))?;
        // Only a turn that began takes the place: a refused one leaves the running turn's
        // cancel where a Ctrl-C or the caller's event will find it.
        if let Ok(mut slot) = self.turn_cancel.lock() {
            *slot = Some(cancel);
        }
        Ok(())
    }

    /// Run the turn to its next event or its end, as `NativeRun.step` does.
    #[pyo3(signature = (sleeps=false))]
    fn step(&self, py: Python<'_>, sleeps: bool) -> PyResult<Py<PyAny>> {
        let next = self.with(py, move |s| match sleeps {
            true => wasiverse::internal::step_turn_handing_out_sleeps(s),
            false => s.step(),
        })?;
        next_to_py(py, next)
    }

    /// The time of the sleep the last step handed out has passed, or the turn was stopped.
    fn answer_slept(&self, py: Python<'_>) -> PyResult<()> {
        self.with(py, |s| s.answer(Answer::Slept))
    }

    /// Whether the turn was told to stop, or the session has ended.
    fn is_cancelled(&self, py: Python<'_>) -> bool {
        let told = (self.turn_cancel.lock())
            .is_ok_and(|slot| slot.as_ref().is_some_and(CancelHandle::is_cancelled));
        told || self.read(py, Session::ended_reason).is_some()
    }

    #[pyo3(signature = (response=None))]
    fn answer_raw(&self, py: Python<'_>, response: Option<Vec<u8>>) -> PyResult<()> {
        self.with(py, move |s| s.answer(Answer::HostCall(response)))
    }

    fn answer_file(&self, py: Python<'_>, reply: &Bound<'_, PyDict>) -> PyResult<()> {
        let result = parse_fs_reply(reply)?;
        self.with(py, move |s| s.answer(Answer::File(result)))
    }

    #[pyo3(signature = (allowed, message=None, fault=None))]
    fn answer_gate(
        &self,
        py: Python<'_>,
        allowed: bool,
        message: Option<String>,
        fault: Option<String>,
    ) -> PyResult<()> {
        let answer = crate::front_tools::gate_answer(allowed, message, fault);
        self.with(py, move |s| s.answer(answer))
    }

    fn answer_tool(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        let answer = crate::front_tools::value_answer(value);
        self.with(py, move |s| s.answer(answer))
    }

    #[pyo3(signature = (denied, message=None, fault=None))]
    fn answer_tool_failed(
        &self,
        py: Python<'_>,
        denied: bool,
        message: Option<String>,
        fault: Option<String>,
    ) -> PyResult<()> {
        let answer = crate::front_tools::tool_failed(denied, message, fault);
        self.with(py, move |s| s.answer(answer))
    }

    fn answer_timeout(&self, py: Python<'_>) -> PyResult<()> {
        self.with(py, |s| s.answer(Answer::Timeout))
    }

    fn answer_cancelled(&self, py: Python<'_>) -> PyResult<()> {
        self.with(py, |s| s.answer(Answer::Cancelled))
    }

    /// The calls this session's turns left running, counted across its turns.
    fn running_calls(&self) -> crate::front_tools::NativeRunningCalls {
        crate::front_tools::NativeRunningCalls(self.running.clone())
    }

    /// How long, in seconds, Python may wait on the gate or the tool the last step handed out.
    fn wait_limit(&self, py: Python<'_>) -> PyResult<Option<f64>> {
        let limit = self.with(py, |s| Ok(s.wait_limit()))?;
        Ok(crate::front_tools::seconds(limit))
    }

    fn answer_ended(
        &self,
        py: Python<'_>,
        kind: String,
        message: String,
        fault: Option<String>,
        abandoned: bool,
    ) -> PyResult<()> {
        let answer = crate::front_tools::ended_answer(kind, message, fault, abandoned);
        self.with(py, move |s| s.answer(answer))
    }

    /// Stop the turn under way, from any thread. A forked child stops nothing: the turn is its
    /// parent's.
    fn cancel(&self) {
        if std::process::id() != self.made_in {
            return;
        }
        if let Ok(slot) = self.turn_cancel.lock()
            && let Some(cancel) = slot.as_ref()
        {
            cancel.cancel();
        }
    }

    /// Stop the turn for a caller that leaves it, by Ctrl-C or a cancelled task, as `cancel`
    /// does, except that a turn whose program had already ended keeps its ending for `leave`.
    fn cancel_leaving(&self) {
        if std::process::id() != self.made_in {
            return;
        }
        if let Ok(slot) = self.turn_cancel.lock()
            && let Some(cancel) = slot.as_ref()
        {
            wasiverse::internal::cancel_leaving(cancel);
        }
    }

    /// Keep the live session's memory as a snapshot, between turns.
    fn snapshot(&self, py: Python<'_>) -> PyResult<NativeSnapshot> {
        let snap = self.with(py, |s| s.snapshot())?;
        Ok(NativeSnapshot::from_core(snap))
    }

    /// End the session, running the program's own shutdown within the session's bound. It waits,
    /// with Python's lock released, for a step or a shutdown under way on another thread, and no
    /// longer than `within_s` when that is given; from the thread doing it, it records the close
    /// and returns. What went wrong on the mounts as
    /// this call ran the shutdown comes back as a turn's record does, or `None` when nothing
    /// did.
    #[pyo3(signature = (within_s=None))]
    fn close(&self, py: Python<'_>, within_s: Option<f64>) -> PyResult<Option<Py<PyAny>>> {
        let longest = match within_s {
            Some(secs) => crate::front::seconds_of("within_s", secs)?,
            None => std::time::Duration::MAX,
        };
        let record = self.with(py, |s| Ok(wasiverse::internal::close(s, longest)))?;
        if record.faults.is_empty() && record.refused.is_empty() {
            return Ok(None);
        }
        Ok(Some(file_record_to_py(py, record)?.into_any()))
    }

    /// Call `work` once the process's timer has ended the session, at its idle time or its
    /// lifetime. It is called on a thread of its own, so a thread that holds Python's lock
    /// keeps no other session past its time.
    fn at_timed_end(&self, work: Py<PyAny>) {
        let Some(session) = self.session() else {
            return;
        };
        wasiverse::internal::at_timed_end(session, move || {
            let call = move || {
                // A process that is shutting Python down frees what `work` would free.
                callers_code::call_from_our_thread(|py| drop(work.call0(py)));
            };
            let _ = std::thread::Builder::new()
                .name("wasiverse-timed-end".into())
                .spawn(call);
        });
    }

    /// Give up the event the last step handed this thread, which it will never answer: the turn
    /// ends here, and the session with it. Python's lock is released, and taken again by each
    /// call of the caller's mounts that the turn's end makes.
    fn abandon(&self, py: Python<'_>) -> PyResult<()> {
        self.with(py, |s| {
            s.abandon();
            Ok(())
        })
    }

    /// End the session for a caller that left its turn, by a cancel or an interrupt: the turn
    /// is given up as `abandon` gives it up, and a turn that had just ended leaves the session
    /// to end with no shutdown, its open files closed with no commit. Python's lock is
    /// released, and taken again by each call of the caller's mounts the end makes.
    fn leave(&self, py: Python<'_>) -> PyResult<()> {
        self.with(py, |s| {
            wasiverse::internal::leave(s);
            Ok(())
        })
    }

    /// Let go of the session without running anything in it: a forked child's copy of a
    /// parent's session. The copy is never dropped, so nothing of it runs in the child.
    fn forget(&self) {
        if !self.forgotten.swap(true, Ordering::AcqRel) {
            std::mem::forget(Arc::clone(&self.session));
        }
    }

    /// The private folder on the host the session sees as `/`, if it has one.
    fn private_root(&self) -> Option<String> {
        self.private_root.clone()
    }

    /// Why the session ended, or will once the shutdown under way returns. A session past its
    /// idle time or its lifetime ends here.
    fn ended(&self, py: Python<'_>) -> Option<String> {
        self.read(py, |s| s.ended_reason().map(|end| end.as_str().to_string()))
    }

    fn shutdown_outcome(&self, py: Python<'_>) -> Option<String> {
        self.read(py, |s| {
            s.shutdown_outcome().map(|outcome| outcome.to_string())
        })
    }

    /// Wait, with Python's lock released, until the session has ended, and return why; `None`
    /// once `backstop_s` seconds have passed, or once a forked child let go of the session. It
    /// applies no bound itself: the process's timer ends an idle session, and this sees it.
    fn wait_ended(&self, py: Python<'_>, backstop_s: f64) -> PyResult<Option<String>> {
        let backstop = crate::front::seconds_of("backstop_s", backstop_s)?;
        let watch = match self.session() {
            Some(session) => wasiverse::internal::end_watch(session),
            None => return Ok(None),
        };
        Ok(py.detach(move || watch.wait(backstop)))
    }
}
