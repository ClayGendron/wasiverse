#![deny(unsafe_code)]
//! The front door, bound for Python: a store and an engine, and runs stepped with Python's lock
//! released. Python answers only what needs the caller's own code: a raw request, a file
//! operation under a mount it serves, and output as it is written.

use crate::convert::{file_record_to_py, host_request_to_py, parse_fs_reply};
use crate::front_session::{self, NativeDoorSession};
use crate::front_tools;
use crate::snapshot::NativeSnapshot;
use crate::{
    NativeArtifactsMissing, NativeDownloadFailed, NativeNotSupported, NativePoolExhausted,
    NativeSessionBusy, NativeSessionEnded, NativeSnapshotFailed, NativeSnapshotMismatch,
    NativeUnknownProgram,
};
use pyo3::exceptions::{PyOSError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use wasiverse::results::{DisplayData, Results};
use wasiverse::{
    Answer, Cache, CancelHandle, Catalog, Completed, Determinism, EngineErrorKind, Errno, Error,
    Event, FsError, FsReply, FsRequest, Grant, HandleFileProvider, Mount, MountSource, Next,
    OnHostCall, OnOutput, OutputKeep, OutputStream, Root, Run, RunOptions, SnapshotFrom,
    StopReason, Wasiverse, WasiverseOptions,
};

/// A mount Python serves. A run stepped by hand hands each of its file operations to Python, so
/// this provider is never asked.
struct ServedByPython;

impl HandleFileProvider for ServedByPython {
    fn serve(&self, _: FsRequest) -> Result<FsReply, FsError> {
        Err(FsError::errno(Errno::NoSys))
    }
}

/// A mount Python serves by path, whose adapter holds each open file whole.
struct ServedByPath(Arc<dyn HandleFileProvider>);

impl HandleFileProvider for ServedByPath {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        self.0.serve(request)
    }

    fn copies_open_files(&self) -> bool {
        true
    }
}

/// The front door's error as the Python exception the library raises for it.
pub fn error_to_py(err: Error) -> PyErr {
    let message = err.to_string();
    // One map, on the front door's stable code; the details are the variant's fields.
    match (err.code(), err) {
        ("SESSION_ENDED", Error::SessionEnded { reason, .. }) => {
            NativeSessionEnded::new_err(reason)
        }
        ("SESSION_BUSY", Error::SessionBusy { message, .. }) => NativeSessionBusy::new_err(message),
        (
            "SNAPSHOT_FAILED",
            Error::SnapshotFailed {
                reason, completed, ..
            },
        ) => {
            let Some(out) = completed else {
                return NativeSnapshotFailed::new_err((message, reason));
            };
            Python::attach(|py| {
                let d = PyDict::new(py);
                let filled = (|| -> PyResult<()> {
                    d.set_item("exit_code", out.exit_code)?;
                    d.set_item("stopped", out.stopped.as_ref().map(StopReason::as_str))?;
                    d.set_item("fuel_used", py.None())?;
                    d.set_item("stdout", PyBytes::new(py, &out.stdout))?;
                    d.set_item("stderr", PyBytes::new(py, &out.stderr))
                })();
                match filled {
                    Ok(()) => NativeSnapshotFailed::new_err((message, reason, d.unbind())),
                    Err(_) => NativeSnapshotFailed::new_err((message, reason)),
                }
            })
        }
        // An error of the host's file system is the host's own, which Python names OSError.
        (_, Error::Io(_)) => PyOSError::new_err(message),
        // An engine error is a RuntimeError with the engine's message, but for three kinds that
        // Python names with a type of its own. A failure of the host's file system is OSError
        // and a setting the engine refused is ValueError, each in its own words alone, without
        // the words the engine's message puts first to name the kind. A pool with every
        // instance in use is the library's own error for it, with the engine's message.
        (_, Error::Engine(e)) => match e.kind() {
            EngineErrorKind::Io => PyOSError::new_err(wasiverse::internal::engine_error_detail(&e)),
            EngineErrorKind::Config => {
                PyValueError::new_err(wasiverse::internal::engine_error_detail(&e))
            }
            EngineErrorKind::PoolExhausted => NativePoolExhausted::new_err(message),
            _ => PyRuntimeError::new_err(message),
        },
        ("NOT_DOWNLOADED", _) => NativeArtifactsMissing::new_err(message),
        ("DOWNLOAD_FAILED", _) => NativeDownloadFailed::new_err(message),
        ("UNKNOWN_PROGRAM", _) => NativeUnknownProgram::new_err(message),
        ("NOT_SUPPORTED", _) => NativeNotSupported::new_err(message),
        ("SNAPSHOT_MISMATCH", _) => NativeSnapshotMismatch::new_err(message),
        ("INVALID" | "INVALID_GRANT", _) => PyValueError::new_err(message),
        _ => PyRuntimeError::new_err(message),
    }
}

/// A catalog given as JSON, in the shape of the built-in one, checked as the built-in one is.
pub(crate) fn parse_catalog(json: &str) -> PyResult<Catalog> {
    wasiverse::internal::catalog_from_json(json)
        .map_err(|e| PyValueError::new_err(format!("the catalog given: {e}")))
}

/// A store and an engine that runs its programs.
#[pyclass(name = "NativeWasiverse", module = "wasiverse._native", frozen)]
pub struct NativeWasiverse {
    inner: Arc<Wasiverse>,
    /// The process that made the front door.
    made_in: u32,
}

impl Drop for NativeWasiverse {
    /// A forked child never frees its parent's front door. Freeing one takes locks, and a thread
    /// of the parent may have held one at the fork; that thread is not in the child, so the wait
    /// would never end. The child keeps the front door for its whole life instead.
    fn drop(&mut self) {
        if std::process::id() != self.made_in {
            std::mem::forget(Arc::clone(&self.inner));
        }
    }
}

#[pymethods]
impl NativeWasiverse {
    /// The store at `store`, else `$WASIVERSE_STORE` or the platform's folder, and the
    /// compile cache at `cache_dir`, else the default one, or none with `disable_cache`. A pooled
    /// front door keeps instances of at most 1 GiB ready; one that is not pooled makes each on
    /// demand. `catalog`, as JSON, stands in for the built-in catalog. `trust_copied_cache` loads
    /// a cache copied from another folder or host.
    #[new]
    #[pyo3(signature = (store=None, cache_dir=None, disable_cache=false, pooling=false, catalog=None, trust_copied_cache=false))]
    fn new(
        store: Option<String>,
        cache_dir: Option<String>,
        disable_cache: bool,
        pooling: bool,
        catalog: Option<String>,
        trust_copied_cache: bool,
    ) -> PyResult<Self> {
        let cache = match (disable_cache, cache_dir) {
            (true, _) => Cache::Off,
            (false, Some(dir)) => Cache::Folder(PathBuf::from(dir)),
            (false, None) => Cache::Default,
        };
        let catalog = catalog.map(|json| parse_catalog(&json)).transpose()?;
        let mut options = WasiverseOptions::default();
        options.store = store.map(PathBuf::from);
        options.catalog = catalog;
        options.cache = cache;
        options.trust_copied_cache = trust_copied_cache;
        options.pooling = pooling;
        let door = Wasiverse::with_options(options).map_err(error_to_py)?;
        Ok(Self {
            inner: Arc::new(door),
            made_in: std::process::id(),
        })
    }

    /// The packages `program` carries, as (name, version, imports), read without starting it.
    fn packages(
        &self,
        py: Python<'_>,
        program: String,
    ) -> PyResult<Vec<(String, String, Vec<String>)>> {
        let wv = Arc::clone(&self.inner);
        let listed = py
            .detach(move || wv.packages(&program))
            .map_err(error_to_py)?;
        Ok(listed
            .into_iter()
            .map(|p| (p.name, p.version, p.imports))
            .collect())
    }

    /// Every catalog program, by tier and then name, and whether the store holds the files a run
    /// of it reads.
    fn catalog(&self, py: Python<'_>) -> PyResult<Vec<Py<PyAny>>> {
        let mut out = Vec::new();
        for p in self.inner.catalog() {
            let d = PyDict::new(py);
            d.set_item("name", p.name)?;
            d.set_item("aliases", p.aliases)?;
            d.set_item("version", p.version)?;
            d.set_item("license", p.license)?;
            d.set_item("description", p.description)?;
            d.set_item("downloaded", p.downloaded)?;
            d.set_item("sessions", p.sessions)?;
            d.set_item("snapshots", p.snapshots)?;
            d.set_item("tools", p.tools)?;
            d.set_item("packages", p.packages)?;
            out.push(d.into_any().unbind());
        }
        Ok(out)
    }

    /// The manual of any name the catalog answers to, whether or not it is installed. A name it
    /// does not answer to is refused with every name and alias it does.
    fn manual(&self, name: &str) -> PyResult<&'static str> {
        self.inner
            .manual(name)
            .ok_or_else(|| error_to_py(wasiverse::internal::unknown_name(&self.inner, name)))
    }

    /// Open a session of the catalog program `program`. `serve` answers the file operations
    /// under the caller's mounts that come while the session opens or closes.
    #[pyo3(signature = (program, options, serve=None))]
    fn open_session(
        &self,
        py: Python<'_>,
        program: String,
        options: &Bound<'_, PyDict>,
        serve: Option<Py<PyAny>>,
    ) -> PyResult<NativeDoorSession> {
        let opts = front_session::session_options(options, serve)?;
        let wv = Arc::clone(&self.inner);
        let session = py
            .detach(move || front_session::unless_left(|| wv.open_session(&program, opts)))?
            .map_err(error_to_py)?;
        Ok(NativeDoorSession::new(session))
    }

    /// Run code, or the imports of `packages` (every listed package with `all_packages`), in a
    /// new session of `program`, and keep its memory as a snapshot. `serve` answers the file
    /// operations under the caller's mounts, and `on_host_call` the program's raw requests.
    #[pyo3(signature = (program, code, packages, all_packages, options, serve=None, on_host_call=None))]
    #[allow(clippy::too_many_arguments)]
    fn make_snapshot(
        &self,
        py: Python<'_>,
        program: String,
        code: Option<String>,
        packages: Option<Vec<String>>,
        all_packages: bool,
        options: &Bound<'_, PyDict>,
        serve: Option<Py<PyAny>>,
        on_host_call: Option<Py<PyAny>>,
    ) -> PyResult<NativeSnapshot> {
        let from = match (code, packages) {
            (Some(code), _) => SnapshotFrom::Code(code),
            (None, Some(names)) => SnapshotFrom::Packages(names),
            (None, None) if all_packages => SnapshotFrom::AllPackages,
            (None, None) => SnapshotFrom::Code(String::new()),
        };
        let mut opts = front_session::session_options(options, serve)?;
        if let Some(host) = on_host_call {
            opts.on_host_call = Some(OnHostCall::new(move |frame| {
                crate::callers_code::call(|py| {
                    let reply = host.call1(py, (PyBytes::new(py, frame),)).ok()?;
                    reply.extract::<Option<Vec<u8>>>(py).ok().flatten()
                })
            }));
        }
        let wv = Arc::clone(&self.inner);
        let snap = py
            .detach(move || front_session::unless_left(|| wv.make_snapshot(&program, from, opts)))?
            .map_err(error_to_py)?;
        Ok(NativeSnapshot::from_core(snap))
    }

    /// Check that `snapshot` can start a session or a run here: the program that made it is in
    /// the store with the same files.
    fn check_snapshot(&self, py: Python<'_>, snapshot: &NativeSnapshot) -> PyResult<()> {
        let snap = snapshot.inner.clone();
        let wv = Arc::clone(&self.inner);
        py.detach(move || wv.check_snapshot(&snap))
            .map_err(error_to_py)
    }

    /// Start the catalog program `program` with `args` after its name, to step by hand.
    fn start(
        &self,
        py: Python<'_>,
        program: String,
        args: Vec<String>,
        options: &Bound<'_, PyDict>,
    ) -> PyResult<NativeRun> {
        let opts = run_options(options, Arc::new(ServedByPython))?;
        let wv = Arc::clone(&self.inner);
        let run = py
            .detach(move || {
                let argv: Vec<&str> = args.iter().map(String::as_str).collect();
                wv.start(&program, &argv, opts)
            })
            .map_err(error_to_py)?;
        Ok(NativeRun::new(run))
    }

    /// Start a module of the caller's own, `args` the whole argument list it sees.
    fn start_wasm(
        &self,
        py: Python<'_>,
        wasm: Vec<u8>,
        args: Vec<String>,
        options: &Bound<'_, PyDict>,
    ) -> PyResult<NativeRun> {
        let opts = run_options(options, Arc::new(ServedByPython))?;
        let wv = Arc::clone(&self.inner);
        let run = py
            .detach(move || {
                let argv: Vec<&str> = args.iter().map(String::as_str).collect();
                wv.start_wasm(&wasm, &argv, opts)
            })
            .map_err(error_to_py)?;
        Ok(NativeRun::new(run))
    }
}

/// A run in progress. Each step runs with Python's lock released; a cancel reaches the run while
/// a step is under way.
#[pyclass(name = "NativeRun", module = "wasiverse._native", frozen)]
pub struct NativeRun {
    cancel: CancelHandle,
    running: wasiverse::tools::RunningCalls,
    inner: Mutex<Option<Run>>,
    /// The process that started the run.
    made_in: u32,
}

impl Drop for NativeRun {
    /// A forked child never ends its parent's run. Ending one removes the run's private folder,
    /// which is the parent's and still in use, and takes locks a thread of the parent may have
    /// held at the fork. The child keeps its copy of the run for its whole life instead.
    fn drop(&mut self) {
        if std::process::id() != self.made_in {
            let slot = match self.inner.get_mut() {
                Ok(slot) => slot,
                Err(poisoned) => poisoned.into_inner(),
            };
            if let Some(run) = slot.take() {
                std::mem::forget(run);
            }
        }
    }
}

impl NativeRun {
    fn new(run: Run) -> Self {
        Self {
            cancel: run.cancel_handle(),
            running: run.running_calls(),
            inner: Mutex::new(Some(run)),
            made_in: std::process::id(),
        }
    }

    /// Whether this process is a forked copy of the one that started the run.
    fn in_a_child(&self) -> bool {
        std::process::id() != self.made_in
    }

    /// Refuse a forked child before it touches the run: the run is its parent's, and the lock
    /// over it may have been held by a thread of the parent at the fork.
    fn refuse_a_child(&self) -> PyResult<()> {
        if self.in_a_child() {
            return Err(error_to_py(wasiverse::internal::fork_refusal()));
        }
        Ok(())
    }

    fn take(&self) -> PyResult<Run> {
        self.refuse_a_child()?;
        self.inner
            .lock()
            .map_err(|_| PyRuntimeError::new_err("the run's lock is poisoned"))?
            .take()
            .ok_or_else(|| PyRuntimeError::new_err("the run has ended or is being stepped"))
    }

    fn put(&self, run: Run) {
        if let Ok(mut slot) = self.inner.lock() {
            *slot = Some(run);
        }
    }

    fn answer(&self, answer: Answer) -> PyResult<()> {
        self.refuse_a_child()?;
        let mut slot = self
            .inner
            .lock()
            .map_err(|_| PyRuntimeError::new_err("the run's lock is poisoned"))?;
        match slot.as_mut() {
            Some(run) => run.answer(answer).map_err(error_to_py),
            None => Err(PyRuntimeError::new_err("the run has ended")),
        }
    }
}

#[pymethods]
impl NativeRun {
    /// Run the program to its next event or its end: `{"kind": "raw" | "fs" | "output" |
    /// "done", ...}`. With `sleeps`, a sleep of the program's is an event too.
    #[pyo3(signature = (sleeps=false))]
    fn step(&self, py: Python<'_>, sleeps: bool) -> PyResult<Py<PyAny>> {
        let mut run = self.take()?;
        let (run, next) = py.detach(move || {
            let next = match sleeps {
                true => wasiverse::internal::step_handing_out_sleeps(&mut run),
                false => run.step(),
            };
            // A run that ended goes here, with Python's lock released, since its private folder
            // is removed with it.
            let goes_on = matches!(next, Ok(Next::Event(_)));
            (goes_on.then_some(run), next)
        });
        if let Some(run) = run {
            self.put(run);
        }
        next_to_py(py, next.map_err(error_to_py)?)
    }

    /// Answer a raw request with the bytes the program reads back, or `None` for a failure.
    #[pyo3(signature = (response=None))]
    fn answer_raw(&self, response: Option<Vec<u8>>) -> PyResult<()> {
        self.answer(Answer::HostCall(response))
    }

    /// The time of the sleep the last step handed out has passed, or the run was stopped.
    fn answer_slept(&self) -> PyResult<()> {
        self.answer(Answer::Slept)
    }

    /// Whether the run was told to stop.
    fn is_cancelled(&self) -> bool {
        self.cancel.is_cancelled()
    }

    /// Answer a file operation with the reply Python's mount gave.
    fn answer_file(&self, reply: &Bound<'_, PyDict>) -> PyResult<()> {
        self.answer(Answer::File(parse_fs_reply(reply)?))
    }

    /// Answer the gate's call: allowed or refused, refused with a `ToolError`'s message, or
    /// failed closed with a fault.
    #[pyo3(signature = (allowed, message=None, fault=None))]
    fn answer_gate(
        &self,
        allowed: bool,
        message: Option<String>,
        fault: Option<String>,
    ) -> PyResult<()> {
        self.answer(front_tools::gate_answer(allowed, message, fault))
    }

    /// Answer the call that waits with its tool's value.
    fn answer_tool(&self, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.answer(front_tools::value_answer(value))
    }

    /// Answer the call that waits with how its tool failed.
    #[pyo3(signature = (denied, message=None, fault=None))]
    fn answer_tool_failed(
        &self,
        denied: bool,
        message: Option<String>,
        fault: Option<String>,
    ) -> PyResult<()> {
        self.answer(front_tools::tool_failed(denied, message, fault))
    }

    /// The call that waits ran out of time; its gate or tool is left running.
    fn answer_timeout(&self) -> PyResult<()> {
        self.answer(Answer::Timeout)
    }

    /// The call that waits was cancelled; its gate or tool is left running.
    fn answer_cancelled(&self) -> PyResult<()> {
        self.answer(Answer::Cancelled)
    }

    /// The calls this run left running, for Python to say when each ends.
    fn running_calls(&self) -> front_tools::NativeRunningCalls {
        front_tools::NativeRunningCalls(self.running.clone())
    }

    /// How long, in seconds, Python may wait on the gate or the tool the last step handed out;
    /// `None` when nothing bounds it.
    fn wait_limit(&self) -> PyResult<Option<f64>> {
        self.refuse_a_child()?;
        let slot = self
            .inner
            .lock()
            .map_err(|_| PyRuntimeError::new_err("the run's lock is poisoned"))?;
        Ok(front_tools::seconds(
            slot.as_ref().and_then(Run::wait_limit),
        ))
    }

    /// Answer the call that waits as refused before its tool is asked.
    fn answer_ended(
        &self,
        kind: String,
        message: String,
        fault: Option<String>,
        abandoned: bool,
    ) -> PyResult<()> {
        self.answer(front_tools::ended_answer(kind, message, fault, abandoned))
    }

    /// Give up what the last step handed out, if it has no answer yet, and stop the program. The
    /// steps after this ask only for a close with no commit for each file still open.
    fn give_up(&self) -> PyResult<()> {
        self.refuse_a_child()?;
        let mut slot = self
            .inner
            .lock()
            .map_err(|_| PyRuntimeError::new_err("the run's lock is poisoned"))?;
        let run = slot
            .as_mut()
            .ok_or_else(|| PyRuntimeError::new_err("the run has ended"))?;
        wasiverse::internal::give_up(run);
        Ok(())
    }

    /// Stop the run from any thread; it ends with `stopped` set to `"cancelled"`. A forked
    /// child stops nothing: the run is its parent's.
    fn cancel(&self) {
        if self.in_a_child() {
            return;
        }
        self.cancel.cancel();
    }

    /// Stop the run and let go of all it holds, with Python's lock released. A forked child's copy
    /// is kept, not ended: the run and its private folder are the parent's.
    fn close(&self, py: Python<'_>) {
        if self.in_a_child() {
            if let Ok(mut slot) = self.inner.try_lock()
                && let Some(run) = slot.take()
            {
                std::mem::forget(run);
            }
            return;
        }
        self.cancel.cancel();
        let run = self.inner.lock().ok().and_then(|mut slot| slot.take());
        py.detach(move || drop(run));
    }
}

fn stream_name(stream: OutputStream) -> &'static str {
    match stream {
        OutputStream::Stderr => "stderr",
        _ => "stdout",
    }
}

pub(crate) fn next_to_py(py: Python<'_>, next: Next) -> PyResult<Py<PyAny>> {
    let d = PyDict::new(py);
    match next {
        Next::Done(done) => {
            d.set_item("kind", "done")?;
            d.set_item("output", completed_to_py(py, done)?)?;
        }
        Next::Event(Event::HostCall { request, .. }) => {
            d.set_item("kind", "raw")?;
            d.set_item("request", PyBytes::new(py, &request))?;
        }
        Next::Event(Event::File { mount, request, .. }) => {
            d.set_item("kind", "fs")?;
            d.set_item("mount", mount)?;
            d.set_item("request", host_request_to_py(py, request)?)?;
        }
        Next::Event(Event::Output(chunk)) => {
            d.set_item("kind", "output")?;
            d.set_item("stream", stream_name(chunk.stream))?;
            d.set_item("data", PyBytes::new(py, &chunk.data))?;
            d.set_item("truncated", chunk.truncated)?;
        }
        Next::Event(Event::Gate { call, .. }) => {
            d.set_item("kind", "gate")?;
            front_tools::call_to_py(py, &d, &call)?;
        }
        Next::Event(Event::Tool { call, .. }) => {
            d.set_item("kind", "tool")?;
            front_tools::call_to_py(py, &d, &call)?;
        }
        Next::Event(Event::Sleep { duration, .. }) => {
            d.set_item("kind", "sleep")?;
            d.set_item("seconds", duration.as_secs_f64())?;
        }
        Next::Event(other) => {
            return Err(PyRuntimeError::new_err(format!(
                "an event this library does not answer: {other:?}"
            )));
        }
    }
    Ok(d.into_any().unbind())
}

pub fn completed_to_py(py: Python<'_>, done: Completed) -> PyResult<Py<PyAny>> {
    let d = PyDict::new(py);
    d.set_item("exit_code", done.exit_code)?;
    d.set_item("stopped", done.stopped.as_ref().map(StopReason::as_str))?;
    d.set_item("stdout", PyBytes::new(py, &done.stdout))?;
    d.set_item("stderr", PyBytes::new(py, &done.stderr))?;
    d.set_item("fuel_used", done.fuel_used)?;
    let truncated: Vec<&str> = done.truncated.iter().map(|s| stream_name(*s)).collect();
    d.set_item("truncated", truncated)?;
    d.set_item("snapshot_memory_sha256", done.snapshot_memory_sha256)?;
    d.set_item("file_record", file_record_to_py(py, done.files)?)?;
    d.set_item("tools", front_tools::record_to_py(py, done.tools)?)?;
    d.set_item(
        "value",
        done.value.map(|v| display_to_py(py, v)).transpose()?,
    )?;
    let displays = done
        .displays
        .into_iter()
        .map(|v| display_to_py(py, v))
        .collect::<PyResult<Vec<_>>>()?;
    d.set_item("displays", displays)?;
    d.set_item("displays_truncated", done.displays_truncated)?;
    d.set_item("peak_memory_bytes", done.peak_memory_bytes)?;
    Ok(d.into_any().unbind())
}

/// One display as `(data, truncated, stdout_at, stderr_at)`, its data a list of pairs in the
/// order sent, each content a str or bytes.
fn display_to_py(py: Python<'_>, display: wasiverse::results::Display) -> PyResult<Py<PyAny>> {
    let data = PyList::empty(py);
    for (mime, content) in display.data {
        let content = match content {
            DisplayData::Text(t) => t.into_pyobject(py)?.into_any(),
            DisplayData::Bytes(b) => PyBytes::new(py, &b).into_any(),
            // A kind of content this binding does not know yet is left out.
            _ => continue,
        };
        data.append((mime, content))?;
    }
    let out = (
        data,
        display.truncated,
        display.stdout_at,
        display.stderr_at,
    );
    Ok(out.into_pyobject(py)?.into_any().unbind())
}

/// Seconds as a duration, refused when no duration holds them (past about 584 billion years).
pub(crate) fn seconds_of(key: &str, secs: f64) -> PyResult<Duration> {
    Duration::try_from_secs_f64(secs)
        .map_err(|_| PyValueError::new_err(format!("{key} is too large: {secs} seconds")))
}

/// The seconds `key` names, as a duration, or `None` when it is absent or `None`.
pub(crate) fn get_seconds(d: &Bound<'_, PyDict>, key: &str) -> PyResult<Option<Duration>> {
    get::<f64>(d, key)?.map(|s| seconds_of(key, s)).transpose()
}

pub(crate) fn get<'py, T: FromPyObjectOwned<'py>>(
    d: &Bound<'py, PyDict>,
    key: &str,
) -> PyResult<Option<T>> {
    match d.get_item(key)? {
        Some(v) if !v.is_none() => v.extract().map(Some).map_err(Into::into),
        _ => Ok(None),
    }
}

/// A limit as the caller left it. Python sends only the limits its caller named: a key the dict
/// lacks keeps `default`, which is the front door's own; `None` lifts the limit; a value sets it.
pub(crate) fn named<'py, T: FromPyObjectOwned<'py>>(
    d: &Bound<'py, PyDict>,
    key: &str,
    default: Option<T>,
) -> PyResult<Option<T>> {
    match d.get_item(key)? {
        None => Ok(default),
        Some(v) if v.is_none() => Ok(None),
        Some(v) => v.extract().map(Some).map_err(Into::into),
    }
}

/// A time limit in seconds as the caller left it, as [`named`] reads any limit.
pub(crate) fn named_seconds(
    d: &Bound<'_, PyDict>,
    key: &str,
    default: Option<Duration>,
) -> PyResult<Option<Duration>> {
    match d.get_item(key)? {
        None => Ok(default),
        Some(v) if v.is_none() => Ok(None),
        Some(v) => seconds_of(key, v.extract()?).map(Some),
    }
}

/// What a run and a session take alike, apart from their limits.
pub(crate) struct Shared {
    pub env: BTreeMap<String, String>,
    pub grants: Vec<Grant>,
    pub mounts: Vec<Mount>,
    pub root: Option<Root>,
    pub cwd: Option<String>,
    pub import_path: Vec<String>,
    pub local_imports: bool,
    pub results: Results,
    pub host: Option<OnHostCall>,
    pub tools: Vec<wasiverse::tools::Tool>,
    pub gate: Option<wasiverse::tools::Gate>,
    pub determinism: Determinism,
    pub snapshot: Option<wasiverse::Snapshot>,
}

/// The folders, callbacks and start of a run or a session from the dict Python's layer builds
/// of its checked arguments, each mount the caller's code serves served by `provider`.
pub(crate) fn shared(
    d: &Bound<'_, PyDict>,
    provider: Arc<dyn HandleFileProvider>,
) -> PyResult<Shared> {
    let grants: Vec<(String, String, bool)> = get(d, "grants")?.unwrap_or_default();
    // Each mount's files when it holds them in memory, or none when Python's code serves it, and
    // then whether it does by path.
    type HeldFiles = Option<Vec<(String, Vec<u8>)>>;
    let mounts: Vec<(String, bool, HeldFiles, bool)> = get(d, "mounts")?.unwrap_or_default();
    let by_path: Arc<dyn HandleFileProvider> = Arc::new(ServedByPath(Arc::clone(&provider)));
    let root = match (get::<bool>(d, "root_private")?, get::<String>(d, "root")?) {
        (_, Some(folder)) => Some(Root::Folder(PathBuf::from(folder))),
        (Some(true), None) => Some(Root::Private),
        _ => None,
    };
    let snapshot = match d.get_item("snapshot")? {
        Some(s) if !s.is_none() => Some(s.extract::<PyRef<'_, NativeSnapshot>>()?.inner.clone()),
        _ => None,
    };
    let determinism = match d.get_item("determinism")? {
        Some(v) if !v.is_none() => determinism(v.cast::<PyDict>()?)?,
        _ => Determinism::default(),
    };
    let results = match get::<String>(d, "results")?.as_deref() {
        Some("figures") => Results::Figures,
        Some("results") => Results::Values,
        _ => Results::Off,
    };
    Ok(Shared {
        env: get::<BTreeMap<String, String>>(d, "env")?.unwrap_or_default(),
        grants: grants
            .into_iter()
            .map(|(host_path, sandbox_path, writable)| {
                let mut grant = Grant::read_only(PathBuf::from(host_path), sandbox_path);
                grant.writable = writable;
                grant
            })
            .collect(),
        mounts: mounts
            .into_iter()
            .map(|(sandbox_path, writable, held, is_by_path)| {
                let source = match held {
                    Some(files) => MountSource::Memory(files.into_iter().collect()),
                    None if is_by_path => MountSource::Provider(Arc::clone(&by_path)),
                    None => MountSource::Provider(Arc::clone(&provider)),
                };
                let mut mount = Mount::read_only(source, sandbox_path);
                mount.writable = writable;
                mount
            })
            .collect(),
        root,
        cwd: get(d, "cwd")?,
        import_path: get(d, "import_path")?.unwrap_or_default(),
        local_imports: get(d, "local_imports")?.unwrap_or(false),
        results,
        host: get::<bool>(d, "on_host_call")?
            .unwrap_or(false)
            .then(|| OnHostCall::new(|_| None)),
        tools: front_tools::tools_from_py(get(d, "tools")?)?,
        // A gate Python runs: the front door hands each call to it as an event and never calls
        // the function here.
        gate: get::<bool>(d, "gate")?.unwrap_or(false).then(|| {
            wasiverse::tools::Gate::new(|_| {
                Err(wasiverse::Error::Invalid {
                    message: "a Python gate runs in Python".to_string(),
                })
            })
        }),
        determinism,
        snapshot,
    })
}

/// Which bytes of a stream past its limit the dict asks to keep.
pub(crate) fn output_keep(d: &Bound<'_, PyDict>) -> PyResult<OutputKeep> {
    Ok(match get::<String>(d, "output_keep")?.as_deref() {
        Some("tail") => OutputKeep::Tail,
        _ => OutputKeep::Head,
    })
}

/// The front door's run options from the dict Python's layer builds of its checked arguments:
/// the front door's own, with what the caller named in their place.
pub(crate) fn run_options(
    d: &Bound<'_, PyDict>,
    provider: Arc<dyn HandleFileProvider>,
) -> PyResult<RunOptions> {
    let entrypoint = match get::<String>(d, "entrypoint")?.as_deref() {
        None | Some("command") => wasiverse::Entrypoint::Command,
        Some("reactor") => wasiverse::Entrypoint::Reactor,
        Some(name) => wasiverse::Entrypoint::Export(name.to_string()),
    };
    let own = RunOptions::default();
    let shared = shared(d, provider)?;
    let mut opts = RunOptions::default();
    opts.entrypoint = entrypoint;
    opts.results = shared.results;
    opts.allow_host_call = get(d, "allow_host_call")?.unwrap_or(false);
    opts.env = shared.env;
    opts.stdin = get(d, "stdin")?.unwrap_or_default();
    opts.grants = shared.grants;
    opts.mounts = shared.mounts;
    opts.root = shared.root;
    opts.cwd = shared.cwd;
    opts.import_path = shared.import_path;
    opts.local_imports = shared.local_imports;
    opts.max_memory_bytes = named(d, "max_memory_bytes", own.max_memory_bytes)?;
    opts.timeout = named_seconds(d, "timeout_s", own.timeout)?;
    opts.max_fuel = named(d, "max_fuel", own.max_fuel)?;
    opts.max_output_bytes = named(d, "max_output_bytes", own.max_output_bytes)?;
    opts.output_keep = output_keep(d)?;
    opts.max_file_calls = named(d, "max_file_calls", own.max_file_calls)?;
    opts.max_open_files = named(d, "max_open_files", own.max_open_files)?;
    opts.max_host_call_bytes = named(d, "max_host_call_bytes", own.max_host_call_bytes)?;
    opts.max_staged_bytes = named(d, "max_staged_bytes", own.max_staged_bytes)?;
    opts.on_host_call = shared.host;
    opts.tools = shared.tools;
    opts.gate = shared.gate;
    opts.max_tool_requests = named(d, "max_tool_requests", own.max_tool_requests)?;
    opts.max_tool_request_bytes = named(d, "max_tool_request_bytes", own.max_tool_request_bytes)?;
    opts.on_output = get::<bool>(d, "stream")?
        .unwrap_or(false)
        .then(|| OnOutput::new(|_| {}));
    opts.determinism = shared.determinism;
    opts.snapshot = shared.snapshot;
    opts.max_wasm_bytes = named(d, "max_wasm_bytes", own.max_wasm_bytes)?;
    opts.max_wasm_function_cost = named(d, "max_wasm_function_cost", own.max_wasm_function_cost)?;
    Ok(opts)
}

fn determinism(d: &Bound<'_, PyDict>) -> PyResult<Determinism> {
    let seed = match get::<Vec<u8>>(d, "seed")? {
        Some(bytes) => Some(
            <[u8; 32]>::try_from(bytes)
                .map_err(|_| PyValueError::new_err("determinism seed must be 32 bytes"))?,
        ),
        None => None,
    };
    let d0 = Determinism::default();
    let mut fixed = Determinism::default();
    fixed.seed = seed;
    fixed.realtime_start_ns = get(d, "realtime_start_ns")?;
    fixed.monotonic_start_ns = get(d, "monotonic_start_ns")?;
    fixed.tick_per_call_ns = get(d, "tick_per_call_ns")?.unwrap_or(d0.tick_per_call_ns);
    fixed.advance_on_poll_sleep =
        get(d, "advance_on_poll_sleep")?.unwrap_or(d0.advance_on_poll_sleep);
    fixed.sort_readdir = get(d, "sort_readdir")?.unwrap_or(d0.sort_readdir);
    fixed.normalize_filestat = get(d, "normalize_filestat")?.unwrap_or(d0.normalize_filestat);
    fixed.canonicalize_nans = get(d, "canonicalize_nans")?.unwrap_or(d0.canonicalize_nans);
    Ok(fixed)
}

/// The library's deterministic preset for a 32-byte seed, as the fields `Determinism`
/// takes.
#[pyfunction]
pub fn deterministic_preset(py: Python<'_>, seed: Vec<u8>) -> PyResult<Py<PyAny>> {
    let seed = <[u8; 32]>::try_from(seed)
        .map_err(|_| PyValueError::new_err("determinism seed must be 32 bytes"))?;
    let p = Determinism::deterministic(seed);
    let d = PyDict::new(py);
    d.set_item("seed", PyBytes::new(py, &seed))?;
    d.set_item("realtime_start_ns", p.realtime_start_ns)?;
    d.set_item("monotonic_start_ns", p.monotonic_start_ns)?;
    d.set_item("tick_per_call_ns", p.tick_per_call_ns)?;
    d.set_item("advance_on_poll_sleep", p.advance_on_poll_sleep)?;
    d.set_item("sort_readdir", p.sort_readdir)?;
    d.set_item("normalize_filestat", p.normalize_filestat)?;
    d.set_item("canonicalize_nans", p.canonicalize_nans)?;
    Ok(d.into_any().unbind())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A front door over an empty folder, with no compile cache.
    fn door(folder: &std::path::Path) -> NativeWasiverse {
        std::fs::create_dir_all(folder).expect("the folder is made");
        let store = Some(folder.to_string_lossy().into_owned());
        NativeWasiverse::new(store, None, true, false, None, false)
            .unwrap_or_else(|_| panic!("a front door over an empty folder opens"))
    }

    #[test]
    fn a_front_door_is_freed_where_it_was_made_and_kept_in_any_other_process() {
        let folder = std::env::temp_dir().join(format!("wasiverse-door-{}", std::process::id()));

        let made_here = door(&folder);
        let held = Arc::downgrade(&made_here.inner);
        drop(made_here);
        assert_eq!(held.strong_count(), 0, "the process that made it frees it");

        let mut made_elsewhere = door(&folder);
        made_elsewhere.made_in = std::process::id().wrapping_add(1);
        let held = Arc::downgrade(&made_elsewhere.inner);
        drop(made_elsewhere);
        assert_eq!(held.strong_count(), 1, "another process keeps it");

        let _ = std::fs::remove_dir(&folder);
    }
}
