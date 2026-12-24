#![deny(unsafe_code)]
//! The Node-API binding for Node 22 and Bun 1.2, over the `wasiverse` front door alone.
//!
//! `NativeWasiverse` starts runs and opens sessions; `NativeRun` and `NativeSession` step them,
//! on the JavaScript thread or on a dedicated worker thread for a promise, and take the answer
//! to each event the step hands out. The JavaScript layer calls the caller's functions.

mod convert;
mod events;
mod options;
mod panics;
mod places;
mod planted;
mod process;
mod snapshots;
mod worker;

use crate::convert::{MAX_JS_SAFE_INTEGER, coded_error, invalid, lib_err, options_of, text};
use crate::events::{Message, answer_of, file_event, message_of};
use crate::options::SentBytes;
use crate::panics::{barrier, panic_text};
use crate::planted::planted;
use crate::process::{acquire_worker_pool, begin_env_task, worker_pool};
use crate::snapshots::NativeSnapshot;
use crate::worker::{Stage, WorkerPool};
use napi::bindgen_prelude::{AsyncTask, BufferSlice, Either};
use napi::{Env, JsFunction, JsObject, Result, Task};
use napi_derive::napi;
use serde_json::{Value, json};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use wasiverse::tools::RunningCalls;
use wasiverse::{
    Answer, Cache, CancelHandle, Catalog, Errno, FsError, FsReply, FsRequest, Next, Run, Session,
    Snapshot, SnapshotFrom, Wasiverse, WasiverseOptions,
};

/// The bytes the writable mounts of a run or a session with these options may hold together;
/// the mounts JavaScript serves count against the same bound.
#[napi(catch_unwind)]
pub fn staged_bytes_limit(options: String) -> Result<f64> {
    options::staged_bytes_limit(&options_of(&options)?).map(|n| n as f64)
}

/// The time making a snapshot with these session options may take, in milliseconds, read back
/// from the options this binding builds; `null` for no bound.
#[napi(catch_unwind)]
pub fn snapshot_deadline_ms(options: String) -> Result<Option<f64>> {
    options::snapshot_deadline_ms(&options_of(&options)?)
}

/// The library's deterministic preset for a seed given as 64 hexadecimal characters.
#[napi(catch_unwind)]
pub fn deterministic(seed_hex: String) -> Result<Value> {
    options::deterministic(&seed_hex)
}

/// The tool protocol's version, as the program sees it.
#[napi]
pub const PROTOCOL_VERSION: u32 = wasiverse::tools::PROTOCOL_VERSION;

/// The version this addon was built at, which the package that loads it holds to its own.
#[napi]
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// The first warning about the compiled-module cache that JavaScript has not yet taken.
#[napi(catch_unwind)]
pub fn take_cache_warning() -> Option<String> {
    crate::process::take_cache_warning()
}

/// A store, a catalog and the engines that run its programs.
#[napi]
pub struct NativeWasiverse {
    inner: Arc<Wasiverse>,
}

/// The longest part of a name, in bytes, that a program can open: a memory source refuses a
/// longer one when it is made.
#[napi]
pub const MAX_NAME_BYTES: u32 = wasiverse::internal::MAX_NAME_BYTES as u32;

/// Present only in an addon built with the test switches, which a package that ships lacks.
#[cfg(feature = "test-switches")]
#[napi]
pub const TEST_SWITCHES: bool = true;

/// The catalog a check names for its front door, in an addon built with the test switches.
#[cfg(feature = "test-switches")]
fn test_catalog(o: &Value) -> Result<Option<Catalog>> {
    let Some(path) = text(o, "testCatalogPath") else {
        return Ok(None);
    };
    let toml = std::fs::read_to_string(path)
        .map_err(|e| invalid(format!("cannot read the catalog {path}: {e}")))?;
    Ok(Some(
        Catalog::from_toml_str(&toml).map_err(|e| invalid(format!("{path}: {e}")))?,
    ))
}

/// An addon that ships has no test switches, so the built-in catalog is the only one.
#[cfg(not(feature = "test-switches"))]
fn test_catalog(_: &Value) -> Result<Option<Catalog>> {
    Ok(None)
}

fn front_door_options(o: &Value) -> Result<WasiverseOptions> {
    let catalog = test_catalog(o)?;
    let cache = if o.get("disableCache").and_then(Value::as_bool) == Some(true) {
        Cache::Off
    } else {
        text(o, "cacheDir").map_or(Cache::Default, |d| Cache::Folder(PathBuf::from(d)))
    };
    let mut options = WasiverseOptions::default();
    options.store = text(o, "store").map(PathBuf::from);
    options.catalog = catalog;
    options.cache = cache;
    options.pooling = o.get("pooling").and_then(Value::as_bool).unwrap_or(false);
    options.trust_copied_cache = o.get("trustCopiedCache").and_then(Value::as_bool) == Some(true);
    options.protected = match o.get("protected") {
        None | Some(Value::Null) => Vec::new(),
        Some(v) => serde_json::from_value::<Vec<String>>(v.clone())
            .map_err(|_| invalid("protected must be an array of folder paths"))?
            .into_iter()
            .map(PathBuf::from)
            .collect(),
    };
    Ok(options)
}

fn arg_refs(args: &[String]) -> Vec<&str> {
    args.iter().map(String::as_str).collect()
}

/// Start a run of a catalog program, which `cancel` stops.
fn start_program(
    door: &Wasiverse,
    program: &str,
    args: &[String],
    (options, mut sent): (&str, SentBytes),
    snapshot: Option<Snapshot>,
    cancel: &CancelHandle,
) -> Result<Run> {
    let mut opts = options::run_options(&options_of(options)?, &mut sent)?;
    opts.snapshot = snapshot;
    opts.cancel = Some(cancel.clone());
    door.start(program, &arg_refs(args), opts).map_err(lib_err)
}

/// Start a run of the module `wasm` gives, which `cancel` stops. The options are read before the
/// module is.
fn start_module<'w>(
    door: &Wasiverse,
    wasm: impl FnOnce() -> Result<std::borrow::Cow<'w, [u8]>>,
    args: &[String],
    (options, mut sent): (&str, SentBytes),
    cancel: &CancelHandle,
) -> Result<Run> {
    planted("start");
    let mut opts = options::run_options(&options_of(options)?, &mut sent)?;
    opts.cancel = Some(cancel.clone());
    door.start_wasm(&wasm()?, &arg_refs(args), opts)
        .map_err(lib_err)
}

/// The module in the file at `path`. A file that cannot be read has a code the JavaScript layer
/// makes a refusal of, with Node's own error as its cause.
fn read_module(path: &str) -> Result<Vec<u8>> {
    wasiverse::internal::read_file_bytes(path.as_ref())
        .map_err(|e| coded_error("ERR_WASIVERSE_WASM_FILE", e))
}

#[napi]
impl NativeWasiverse {
    #[napi(constructor, catch_unwind)]
    pub fn new(options: Option<String>) -> Result<Self> {
        let o = match options {
            Some(text) => options_of(&text)?,
            None => Value::Null,
        };
        crate::process::listen_for_cache_warnings();
        crate::panics::keep_for_errors();
        let door = Wasiverse::with_options(front_door_options(&o)?).map_err(lib_err)?;
        Ok(Self {
            inner: Arc::new(door),
        })
    }

    #[napi(catch_unwind)]
    pub fn download(
        &self,
        names: Vec<String>,
        from_dir: Option<String>,
    ) -> AsyncTask<DownloadTask> {
        AsyncTask::new(DownloadTask {
            door: Arc::clone(&self.inner),
            names,
            from_dir: from_dir.map(PathBuf::from),
        })
    }

    /// Start a run of a catalog program. `bytes` are the stdin and the memory files the options
    /// name by their place in it, here and in every call that takes options.
    #[napi(catch_unwind)]
    pub fn start(
        &self,
        program: String,
        args: Vec<String>,
        options: String,
        bytes: Vec<BufferSlice<'_>>,
        snapshot: Option<&NativeSnapshot>,
    ) -> Result<NativeRun> {
        let snapshot = snapshot.map(|s| (*s.inner).clone());
        let cancel = CancelHandle::new();
        let given = (options.as_str(), SentBytes::copied(&bytes));
        let run = start_program(&self.inner, &program, &args, given, snapshot, &cancel)?;
        Ok(NativeRun::new(Begun::Started(Box::new(run)), cancel))
    }

    /// As `start`, with the start made by the run's first step, off JavaScript's thread. What it
    /// refuses is that step's error.
    #[napi(catch_unwind)]
    pub fn start_later(
        &self,
        program: String,
        args: Vec<String>,
        options: String,
        bytes: Vec<BufferSlice<'_>>,
        snapshot: Option<&NativeSnapshot>,
    ) -> NativeRun {
        let snapshot = snapshot.map(|s| (*s.inner).clone());
        let sent = SentBytes::copied(&bytes);
        let door = Arc::clone(&self.inner);
        NativeRun::later(move |cancel| {
            start_program(&door, &program, &args, (&options, sent), snapshot, cancel)
        })
    }

    #[napi(catch_unwind)]
    pub fn start_wasm(
        &self,
        wasm: BufferSlice<'_>,
        args: Vec<String>,
        options: String,
        bytes: Vec<BufferSlice<'_>>,
    ) -> Result<NativeRun> {
        let cancel = CancelHandle::new();
        let wasm = || Ok((&*wasm).into());
        let given = (options.as_str(), SentBytes::copied(&bytes));
        let run = start_module(&self.inner, wasm, &args, given, &cancel)?;
        Ok(NativeRun::new(Begun::Started(Box::new(run)), cancel))
    }

    /// As `start_wasm`, of a module's bytes or of the file that holds them, with the file read
    /// and the module compiled by the run's first step, off JavaScript's thread. The bytes are
    /// copied, since the caller may change them once this returns.
    #[napi(catch_unwind)]
    pub fn start_wasm_later(
        &self,
        wasm: Either<String, BufferSlice<'_>>,
        args: Vec<String>,
        options: String,
        bytes: Vec<BufferSlice<'_>>,
    ) -> NativeRun {
        let sent = SentBytes::copied(&bytes);
        let wasm = match wasm {
            Either::A(path) => Either::A(path),
            Either::B(bytes) => Either::B(bytes.to_vec()),
        };
        let door = Arc::clone(&self.inner);
        NativeRun::later(move |cancel| {
            let module = || match wasm {
                Either::A(path) => read_module(&path).map(Into::into),
                Either::B(bytes) => Ok(bytes.into()),
            };
            start_module(&door, module, &args, (&options, sent), cancel)
        })
    }

    #[napi(catch_unwind)]
    pub fn open_session(
        &self,
        program: String,
        options: String,
        bytes: Vec<BufferSlice<'_>>,
        snapshot: Option<&NativeSnapshot>,
    ) -> Result<NativeSession> {
        let owner = options::new_owner();
        let mut sent = SentBytes::copied(&bytes);
        let mut opts = options::session_options(&options_of(&options)?, &mut sent, owner)?;
        opts.snapshot = snapshot.map(|s| (*s.inner).clone());
        let bounds = [opts.idle_timeout, opts.lifetime];
        let session = self.inner.open_session(&program, opts).map_err(lib_err)?;
        Ok(NativeSession::new(session, owner, bounds))
    }

    /// A snapshot of `program` made from `{code}`, `{packages}`, or `{packages: null}` for every
    /// package the program lists.
    #[napi(catch_unwind)]
    pub fn make_snapshot(
        &self,
        program: String,
        from: String,
        options: String,
        bytes: Vec<BufferSlice<'_>>,
        snapshot: Option<&NativeSnapshot>,
    ) -> Result<NativeSnapshot> {
        let from = options_of(&from)?;
        let from = match (from.get("code"), from.get("packages")) {
            (Some(Value::String(code)), None) => SnapshotFrom::Code(code.clone()),
            (None, Some(Value::Null)) => SnapshotFrom::AllPackages,
            (None, Some(list @ Value::Array(_))) => SnapshotFrom::Packages(
                serde_json::from_value(list.clone())
                    .map_err(|_| invalid("packages must be an array of strings"))?,
            ),
            _ => {
                return Err(invalid(
                    "makeSnapshot takes { code } or { packages }, and not both",
                ));
            }
        };
        let mut sent = SentBytes::copied(&bytes);
        let mut opts = options::session_options(&options_of(&options)?, &mut sent, 0)?;
        opts.snapshot = snapshot.map(|s| (*s.inner).clone());
        self.inner
            .make_snapshot(&program, from, opts)
            .map(NativeSnapshot::new)
            .map_err(lib_err)
    }

    #[napi(catch_unwind)]
    pub fn check_snapshot(&self, snapshot: &NativeSnapshot) -> Result<()> {
        self.inner.check_snapshot(&snapshot.inner).map_err(lib_err)
    }

    #[napi(catch_unwind)]
    pub fn packages(&self, program: String) -> Result<Value> {
        let list = self.inner.packages(&program).map_err(lib_err)?;
        Ok(Value::Array(
            list.into_iter()
                .map(|p| {
                    let text = p.to_string();
                    json!({ "name": p.name, "version": p.version, "imports": p.imports, "text": text })
                })
                .collect(),
        ))
    }

    #[napi(catch_unwind)]
    pub fn catalog(&self) -> Value {
        Value::Array(
            self.inner
                .catalog()
                .into_iter()
                .map(|p| {
                    json!({
                        "name": p.name,
                        "aliases": p.aliases,
                        "version": p.version,
                        "license": p.license,
                        "description": p.description,
                        "downloaded": p.downloaded,
                        "sessions": p.sessions,
                        "snapshots": p.snapshots,
                        "tools": p.tools,
                        "packages": p.packages,
                    })
                })
                .collect(),
        )
    }

    #[napi(catch_unwind)]
    pub fn manual(&self, name: String) -> Option<String> {
        self.inner.manual(&name).map(str::to_string)
    }

    #[napi(catch_unwind)]
    pub fn stats(&self) -> Value {
        let s = self.inner.stats();
        json!({
            "compiled": s.compiled,
            "loadedFromCache": s.loaded_from_cache,
            "writtenToCache": s.written_to_cache,
            "snapshotsMade": s.snapshots_made,
            "snapshotStarts": s.snapshot_starts,
            "sessionsOpen": s.sessions_open,
            "toolThreadsRunning": s.tool_threads_running,
            "toolCallsLeftRunning": s.tool_calls_left_running,
        })
    }
}

/// One file a download checked against its pin, as JavaScript sees it.
#[napi(object)]
pub struct DownloadedFile {
    pub program: String,
    pub role: String,
    pub path: String,
    pub sha256: String,
    pub size_bytes: f64,
}

/// Fetch named programs into the store off the JavaScript thread.
pub struct DownloadTask {
    door: Arc<Wasiverse>,
    names: Vec<String>,
    from_dir: Option<PathBuf>,
}

impl Task for DownloadTask {
    type Output = Vec<wasiverse::DownloadedFile>;
    type JsValue = Vec<DownloadedFile>;

    fn compute(&mut self) -> Result<Self::Output> {
        barrier(|| {
            let names = arg_refs(&self.names);
            match &self.from_dir {
                Some(folder) => self.door.download_from(&names, folder),
                None => self.door.download(&names),
            }
            .map_err(lib_err)
        })
    }

    fn resolve(&mut self, _env: Env, files: Self::Output) -> Result<Self::JsValue> {
        Ok(files
            .into_iter()
            .map(|f| DownloadedFile {
                path: f.path.to_string_lossy().into_owned(),
                program: f.program,
                role: f.role,
                sha256: f.sha256,
                size_bytes: f.size_bytes as f64,
            })
            .collect())
    }
}

/// Something that steps: a run.
trait Stepper: Send + 'static {
    /// Take the next step. With `sleeps`, a sleep of the program's is handed out as an event.
    fn step_once(&mut self, sleeps: bool) -> Result<Next>;
    fn wait_limit(&self) -> Option<std::time::Duration>;
    /// End it, as a close asked for during a step does once the step returns. `true` when the
    /// value is spent and is dropped.
    fn close_now(&mut self) -> bool;
}

/// What starts a run, given the handle that stops it.
type Start = Box<dyn FnOnce(&CancelHandle) -> Result<Run> + Send>;

/// A run, or what starts it. A run of an async call starts in its first step, so its options are
/// read and its module compiled on the worker that steps it.
enum Begun {
    NotYet(Start, CancelHandle),
    Started(Box<Run>),
    /// The start failed, or is under way.
    Spent,
}

impl Begun {
    /// The run, once it has started.
    fn started(&mut self) -> Result<&mut Run> {
        match self {
            Self::Started(run) => Ok(run),
            _ => Err(ran_out()),
        }
    }
}

impl Stepper for Begun {
    fn step_once(&mut self, sleeps: bool) -> Result<Next> {
        if let Self::NotYet(..) = self
            && let Self::NotYet(start, cancel) = std::mem::replace(self, Self::Spent)
        {
            *self = Self::Started(Box::new(start(&cancel)?));
        }
        let run = self.started()?;
        planted("step");
        match sleeps {
            true => wasiverse::internal::step_handing_out_sleeps(run),
            false => run.step(),
        }
        .map_err(lib_err)
    }

    fn wait_limit(&self) -> Option<std::time::Duration> {
        match self {
            Self::Started(run) => run.wait_limit(),
            _ => None,
        }
    }

    fn close_now(&mut self) -> bool {
        true
    }
}

/// The error of a step or a use after a run ended, as the library gives it: the run is dropped
/// once it ends, so its memory goes back at once, and its own answer is said here.
fn ran_out() -> napi::Error {
    lib_err(wasiverse::Error::InvalidState {
        message: "the run has ended".to_string(),
    })
}

fn poisoned() -> napi::Error {
    coded_error("ERR_WASIVERSE_RUNTIME", "a lock was poisoned")
}

/// A stepped run, shared with the worker thread that steps it: one step at a time.
struct Stepped<T> {
    inner: Arc<Mutex<Option<T>>>,
    in_flight: Arc<AtomicBool>,
    /// A close asked for while a step was in flight, done when the step returns.
    close_requested: Arc<AtomicBool>,
    steps: Steps,
}

/// The steps a run or a turn takes on the workers.
#[derive(Default)]
struct Steps {
    /// Whether it has taken one yet.
    taken: AtomicBool,
    /// The number the last one waits under. The first job of a pool is number 1.
    last: AtomicU64,
}

impl Steps {
    /// The stage of the step to be taken now.
    fn next(&self) -> Stage {
        match self.taken.swap(true, Ordering::AcqRel) {
            true => Stage::GoesOn,
            false => Stage::Starts,
        }
    }

    /// The next step is a new turn's first.
    fn begin_again(&self) {
        self.taken.store(false, Ordering::Release);
    }

    /// The run or the turn is stopped, so a step that still waits for a worker is taken now.
    fn stopped(&self) {
        if let Some(pool) = worker_pool() {
            pool.stopped(self.last.load(Ordering::Acquire));
        }
    }
}

impl<T: Stepper> Stepped<T> {
    fn new(value: T) -> Self {
        Self {
            inner: Arc::new(Mutex::new(Some(value))),
            in_flight: Arc::new(AtomicBool::new(false)),
            close_requested: Arc::new(AtomicBool::new(false)),
            steps: Steps::default(),
        }
    }

    /// Close it now, or once the step in flight returns.
    fn close(&self) {
        self.close_requested.store(true, Ordering::Release);
        if self.in_flight.load(Ordering::Acquire) {
            return;
        }
        if let Ok(mut guard) = self.inner.lock() {
            close_if_asked(&mut guard, &self.close_requested);
        }
    }

    /// How long JavaScript may wait on the event the last step handed out, in milliseconds.
    fn wait_ms(&self) -> Option<f64> {
        self.with(|v| Ok(v.wait_limit()))
            .ok()
            .flatten()
            .map(|d| d.as_secs_f64() * 1000.0)
    }

    fn claim(&self) -> Result<()> {
        self.in_flight
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .map(|_| ())
            .map_err(|_| invalid("another run or turn is already under way"))
    }

    /// Use the value between steps. During a step it is refused at once, never waited for, so
    /// JavaScript's thread does not block. A close the last step could not do is done first.
    fn with<R>(&self, f: impl FnOnce(&mut T) -> Result<R>) -> Result<R> {
        if self.in_flight.load(Ordering::Acquire) {
            return Err(invalid("a run or turn is under way; wait for it to end"));
        }
        let mut guard = self.inner.lock().map_err(|_| poisoned())?;
        close_if_asked(&mut guard, &self.close_requested);
        match guard.as_mut() {
            Some(v) => f(v),
            None => Err(ran_out()),
        }
    }

    fn step_sync(&self, done_ends: bool) -> Result<Message> {
        self.claim()?;
        let out = run_or_end(&self.inner, || {
            step_locked(&self.inner, false, done_ends, &self.close_requested)
        });
        step_ended(&self.inner, &self.in_flight, &self.close_requested);
        out
    }

    fn step_async(
        &self,
        env: &mut Env,
        pool: &WorkerPool,
        cancel: CancelHandle,
        done_ends: bool,
    ) -> Result<JsObject> {
        self.claim()?;
        let release = |e| {
            self.in_flight.store(false, Ordering::Release);
            e
        };
        let inner = Arc::clone(&self.inner);
        let in_flight = Arc::clone(&self.in_flight);
        let close = Arc::clone(&self.close_requested);
        let step = move || {
            let outcome = run_or_end(&inner, || step_locked(&inner, true, done_ends, &close));
            step_ended(&inner, &in_flight, &close);
            Ok(outcome)
        };
        step_on_worker(env, pool, &self.steps, cancel, step).map_err(release)
    }
}

/// The error of a panic that ended a run or a session, `what`.
fn ended_by_panic(what: &str, payload: &(dyn std::any::Any + Send)) -> napi::Error {
    coded_error(
        "ERR_WASIVERSE_RUNTIME",
        format!(
            "an internal error ended the {what}: {}",
            panic_text(payload)
        ),
    )
}

/// Run `f` on the run in `inner`. A panic in it ends the run: the run is dropped, so a later
/// use says it has ended, and the panic is an error. A run left as the panic left it could
/// hold its lock poisoned and its step under way forever.
fn run_or_end<T, R>(inner: &Mutex<Option<T>>, f: impl FnOnce() -> Result<R>) -> Result<R> {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|payload| {
        let spent = inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take();
        inner.clear_poison();
        // A run the panic left half done may panic again as it is dropped.
        let _ = catch_unwind(AssertUnwindSafe(move || drop(spent)));
        Err(ended_by_panic("run", &*payload))
    })
}

/// Run `f` on `session`. A panic in it ends the session, which then says it has ended, and the
/// panic is an error. A session left as the panic left it could hold a turn no one will answer,
/// so the event the turn waits on is given up, as the caller that holds it will answer it no
/// more.
fn session_or_end<R>(session: &Session, f: impl FnOnce() -> Result<R>) -> Result<R> {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|payload| {
        let _ = catch_unwind(AssertUnwindSafe(|| session.abandon()));
        Err(ended_by_panic("session", &*payload))
    })
}

/// Run `step` on one of `pool`'s workers, off JavaScript's thread, and settle the promise
/// returned with its value. `step` gives `Err` when it panicked.
fn step_on_worker(
    env: &mut Env,
    pool: &WorkerPool,
    steps: &Steps,
    cancel: CancelHandle,
    step: impl FnOnce() -> std::thread::Result<Result<Message>> + Send + 'static,
) -> Result<JsObject> {
    let guard = begin_env_task(env, cancel)?;
    let ticket = pool
        .reserve(steps.next())
        .map_err(|r| coded_error("ERR_WASIVERSE_RUNTIME", r))?;
    let (deferred, promise) = env.create_deferred::<JsObject, _>()?;
    steps.last.store(ticket.number(), Ordering::Release);
    ticket.submit(move || {
        let outcome = step().unwrap_or_else(|_| {
            Err(coded_error(
                "ERR_WASIVERSE_RUNTIME",
                "a worker panicked during a run or turn",
            ))
        });
        // An environment that has ended, or that ends as it waits for this step, has let go of
        // the promise already, and touching it would end the process.
        if guard.is_env_alive() {
            match outcome {
                Ok(message) => deferred.resolve(move |env| {
                    // An environment that ended after the look above gives none here.
                    if env.raw().is_null() {
                        return Err(coded_error(
                            "ERR_WASIVERSE_RUNTIME",
                            "Node environment is shutting down",
                        ));
                    }
                    message.into_object(&env)
                }),
                Err(e) => deferred.reject(e),
            }
        }
        drop(guard);
    });
    Ok(promise)
}

fn step_locked<T: Stepper>(
    inner: &Mutex<Option<T>>,
    sleeps: bool,
    done_ends: bool,
    close: &AtomicBool,
) -> Result<Message> {
    let mut guard = inner.lock().map_err(|_| poisoned())?;
    close_if_asked(&mut guard, close);
    let Some(value) = guard.as_mut() else {
        return Err(ran_out());
    };
    let next = value.step_once(sleeps);
    if done_ends && matches!(&next, Ok(Next::Done(_)) | Err(_)) {
        *guard = None;
    }
    close_if_asked(&mut guard, close);
    next.map(message_of)
}

/// Mark the step over, then do a close asked for after the step looked for one and before it was
/// marked over. Whatever holds the value by then, a step or a use, does the close itself.
fn step_ended<T: Stepper>(inner: &Mutex<Option<T>>, in_flight: &AtomicBool, close: &AtomicBool) {
    in_flight.store(false, Ordering::Release);
    if close.load(Ordering::Acquire)
        && let Ok(mut guard) = inner.try_lock()
    {
        close_if_asked(&mut guard, close);
    }
}

/// Do a close that was asked for, once.
fn close_if_asked<T: Stepper>(slot: &mut Option<T>, close: &AtomicBool) {
    if !close.swap(false, Ordering::AcqRel) {
        return;
    }
    if slot.as_mut().is_some_and(Stepper::close_now) {
        *slot = None;
    }
}

/// A run started by name or from a module, stepped from JavaScript.
#[napi]
pub struct NativeRun {
    stepped: Stepped<Begun>,
    cancel: CancelHandle,
}

impl NativeRun {
    fn new(run: Begun, cancel: CancelHandle) -> Self {
        Self {
            stepped: Stepped::new(run),
            cancel,
        }
    }

    /// A run that `start` starts in its first step.
    fn later(start: impl FnOnce(&CancelHandle) -> Result<Run> + Send + 'static) -> Self {
        let cancel = CancelHandle::new();
        Self::new(Begun::NotYet(Box::new(start), cancel.clone()), cancel)
    }
}

/// The calls a run or a session left running; JavaScript says here when one of them ends.
#[napi]
pub struct NativeRunningCalls {
    inner: RunningCalls,
}

#[napi]
impl NativeRunningCalls {
    #[napi(catch_unwind)]
    pub fn ended(&self) {
        self.inner.ended();
    }

    #[napi(getter, catch_unwind)]
    pub fn count(&self) -> u32 {
        u32::try_from(self.inner.count()).unwrap_or(u32::MAX)
    }
}

#[napi]
impl NativeRun {
    #[napi(catch_unwind)]
    pub fn step_sync(&self, env: Env) -> Result<JsObject> {
        self.stepped.step_sync(true)?.into_object(&env)
    }

    #[napi(catch_unwind)]
    pub fn step_async(&self, mut env: Env) -> Result<JsObject> {
        let pool = acquire_worker_pool(&mut env)?;
        self.stepped
            .step_async(&mut env, &pool, self.cancel.clone(), true)
    }

    /// Answer the event the last step handed JavaScript. `bytes` are a file read's or a host
    /// call's, and are the whole answer then.
    #[napi(catch_unwind)]
    pub fn answer(
        &self,
        kind: String,
        answer: String,
        bytes: Option<BufferSlice<'_>>,
    ) -> Result<()> {
        let answer = read_answer(&kind, &answer, bytes.as_deref())?;
        run_or_end(&self.stepped.inner, || {
            self.stepped
                .with(|run| run.started()?.answer(answer).map_err(lib_err))
        })
    }

    #[napi(catch_unwind)]
    pub fn cancel(&self) {
        self.cancel.cancel();
        self.stepped.steps.stopped();
    }

    /// How long JavaScript may wait on the gate or the tool the last step handed out.
    #[napi(getter, catch_unwind)]
    pub fn wait_ms(&self) -> Option<f64> {
        self.stepped.wait_ms()
    }

    #[napi(catch_unwind)]
    pub fn running_calls(&self) -> Result<NativeRunningCalls> {
        let inner = self
            .stepped
            .with(|run| Ok(run.started()?.running_calls()))?;
        Ok(NativeRunningCalls { inner })
    }

    #[napi(catch_unwind)]
    pub fn close(&self) {
        self.cancel.cancel();
        self.stepped.steps.stopped();
        self.stepped.close();
    }

    /// Leave the run for JavaScript, whose driver threw and will answer no more. The run is
    /// stepped to its end here: every later call is answered as cancelled without reaching
    /// JavaScript, except a close, which `serve` answers with no commit. A run a panic ended
    /// is gone, and no mount is called.
    #[napi(catch_unwind)]
    pub fn abandon(&self, env: Env, serve: JsFunction) {
        let _ = run_or_end(&self.stepped.inner, || {
            self.stepped.with(|run| {
                wasiverse::internal::leave_run(run.started()?, |mount, request| {
                    serve_by_call(&env, &serve, mount, request)
                });
                Ok(())
            })
        });
    }
}

/// A session of a catalog program, its turns stepped from JavaScript. The front door's session
/// is shared with the worker that steps it, and answers every call at once while a step is in
/// flight; nothing here waits for a step.
#[napi]
pub struct NativeSession {
    session: Arc<Session>,
    program: String,
    turn_cancel: Mutex<CancelHandle>,
    steps: Steps,
    running: RunningCalls,
    /// Waits for the session's end, off JavaScript's thread.
    end: wasiverse::internal::EndWatch,
    /// The number its served mounts know it by, so its close serves them.
    owner: u64,
    /// The idle time and the lifetime it ends at, those left out resolved.
    bounds: [Option<std::time::Duration>; 2],
}

/// A wait for a session's end, off JavaScript's thread.
pub struct WaitEnded {
    end: wasiverse::internal::EndWatch,
    backstop: std::time::Duration,
}

impl Task for WaitEnded {
    type Output = Option<String>;
    type JsValue = Option<String>;

    fn compute(&mut self) -> Result<Self::Output> {
        barrier(|| Ok(self.end.wait(self.backstop)))
    }

    fn resolve(&mut self, _env: Env, reason: Self::Output) -> Result<Self::JsValue> {
        Ok(reason)
    }
}

impl NativeSession {
    fn new(session: Session, owner: u64, bounds: [Option<std::time::Duration>; 2]) -> Self {
        Self {
            owner,
            bounds,
            end: wasiverse::internal::end_watch(&session),
            program: session.program().to_string(),
            running: session.running_calls(),
            session: Arc::new(session),
            turn_cancel: Mutex::new(CancelHandle::new()),
            steps: Steps::default(),
        }
    }

    fn cancel_handle(&self) -> CancelHandle {
        self.turn_cancel
            .lock()
            .map(|c| c.clone())
            .unwrap_or_default()
    }
}

#[napi]
impl NativeSession {
    #[napi(getter, catch_unwind)]
    pub fn program(&self) -> String {
        self.program.clone()
    }

    /// Why the session ended, or will once the shutdown under way returns; `null` while it
    /// lives. A session past its idle time or its lifetime ends here.
    #[napi(getter, catch_unwind)]
    pub fn ended_reason(&self) -> Option<String> {
        self.session
            .ended_reason()
            .map(|end| end.as_str().to_string())
    }

    /// How long the session may be idle, and how long it may live, in milliseconds; `null` for
    /// no bound.
    #[napi(getter, catch_unwind)]
    pub fn bounds_ms(&self) -> Vec<Option<f64>> {
        self.bounds
            .map(|d| d.map(|d| d.as_secs_f64() * 1000.0))
            .to_vec()
    }

    /// Resolves with why the session ended once it has, or `null` once `backstop_ms` has
    /// passed. It applies no bound itself; a test waits here for the session's timer.
    #[napi(catch_unwind)]
    pub fn wait_ended(&self, backstop_ms: f64) -> AsyncTask<WaitEnded> {
        let backstop = std::time::Duration::try_from_secs_f64(backstop_ms.max(0.0) / 1000.0)
            .unwrap_or(std::time::Duration::MAX);
        AsyncTask::new(WaitEnded {
            end: self.end.clone(),
            backstop,
        })
    }

    /// How the program's own shutdown went once the session ended, or `null` before.
    #[napi(getter, catch_unwind)]
    pub fn shutdown_outcome(&self) -> Option<String> {
        self.session
            .shutdown_outcome()
            .map(|outcome| outcome.to_string())
    }

    #[napi(catch_unwind)]
    pub fn start_turn(
        &self,
        code: String,
        options: String,
        bytes: Vec<BufferSlice<'_>>,
    ) -> Result<()> {
        let mut sent = SentBytes::copied(&bytes);
        let mut opts = options::turn_options(&options_of(&options)?, &mut sent)?;
        let cancel = CancelHandle::new();
        opts.cancel = Some(cancel.clone());
        session_or_end(&self.session, || {
            self.session.start(&code, opts).map_err(lib_err)
        })?;
        self.steps.begin_again();
        if let Ok(mut slot) = self.turn_cancel.lock() {
            *slot = cancel;
        }
        Ok(())
    }

    /// How long JavaScript may wait on the gate or the tool the last step handed out.
    #[napi(getter, catch_unwind)]
    pub fn wait_ms(&self) -> Option<f64> {
        self.session.wait_limit().map(|d| d.as_secs_f64() * 1000.0)
    }

    #[napi(catch_unwind)]
    pub fn running_calls(&self) -> NativeRunningCalls {
        NativeRunningCalls {
            inner: self.running.clone(),
        }
    }

    /// Take the turn's next step. A quit ends the turn with the program's shutdown, run in this
    /// step, and `serve` answers each file call it makes to a mount JavaScript serves, as at a
    /// close.
    #[napi(catch_unwind)]
    pub fn step_sync(&self, env: Env, serve: JsFunction) -> Result<JsObject> {
        session_or_end(&self.session, || {
            options::serving(self.owner, server_of(env, serve), || {
                planted("step");
                self.session.step()
            })
            .map(message_of)
            .map_err(lib_err)
        })?
        .into_object(&env)
    }

    #[napi(catch_unwind)]
    pub fn step_async(&self, mut env: Env) -> Result<JsObject> {
        let pool = acquire_worker_pool(&mut env)?;
        let session = Arc::clone(&self.session);
        let step = move || {
            Ok(session_or_end(&session, || {
                planted("step");
                wasiverse::internal::step_turn_handing_out_sleeps(&session)
                    .map(message_of)
                    .map_err(lib_err)
            }))
        };
        step_on_worker(&mut env, &pool, &self.steps, self.cancel_handle(), step)
    }

    /// Answer the event the last step handed JavaScript. `bytes` are a file read's or a host
    /// call's, and are the whole answer then. `serve` answers each file call a panic here makes as
    /// it gives the event up, so the turn's end closes the files on the mounts JavaScript serves,
    /// as an abandon from JavaScript does.
    #[napi(catch_unwind)]
    pub fn answer(
        &self,
        env: Env,
        kind: String,
        answer: String,
        bytes: Option<BufferSlice<'_>>,
        serve: Option<JsFunction>,
    ) -> Result<()> {
        let answer = read_answer(&kind, &answer, bytes.as_deref())?;
        let answered = || {
            session_or_end(&self.session, || {
                planted("answer");
                self.session.answer(answer).map_err(lib_err)
            })
        };
        match serve {
            Some(serve) => options::serving(self.owner, server_of(env, serve), answered),
            None => answered(),
        }
    }

    #[napi(catch_unwind)]
    pub fn cancel_turn(&self) {
        self.cancel_handle().cancel();
        self.steps.stopped();
    }

    #[napi(catch_unwind)]
    pub fn snapshot(&self) -> Result<NativeSnapshot> {
        session_or_end(&self.session, || {
            self.session
                .snapshot()
                .map(NativeSnapshot::new)
                .map_err(lib_err)
        })
    }

    /// End the session, never waiting on a step or a shutdown in flight: the one in flight ends
    /// the session when it is done. An open session's shutdown runs here, and `serve` answers
    /// each file call it makes to a mount JavaScript serves, as a turn's file event is answered.
    #[napi(catch_unwind)]
    pub fn close(&self, env: Env, serve: JsFunction) {
        options::serving(self.owner, server_of(env, serve), || {
            self.session.request_close();
        });
    }

    /// Give up the event the last step handed JavaScript, which it will never answer: the turn
    /// ends here, and the session with it. `serve` answers each file call the turn's end makes
    /// to a mount JavaScript serves.
    #[napi(catch_unwind)]
    pub fn abandon(&self, env: Env, serve: JsFunction) {
        options::serving(self.owner, server_of(env, serve), || self.session.abandon());
    }
}

/// JavaScript's answer to the event of `kind` it was handed. An answer that cannot be read, for
/// any reason, is that event's fault, so the turn goes on and nothing is left waiting: a file call
/// fails with EIO and a recorded fault, a tool or a gate call fails as one that threw, and a host
/// call gets no answer. Only an event of no kind this package answers is an error. A file read's
/// answer is its `bytes`, copied here once.
fn read_answer(kind: &str, text: &str, bytes: Option<&[u8]>) -> Result<Answer> {
    match (kind, bytes) {
        ("file", Some(bytes)) => return Ok(Answer::File(Ok(FsReply::Bytes(bytes.to_vec())))),
        ("raw", Some(bytes)) => return Ok(Answer::HostCall(Some(bytes.to_vec()))),
        ("sleep", _) => return Ok(Answer::Slept),
        _ => {}
    }
    let why = match answer_json(text).and_then(|v| answer_of(&v)) {
        Ok(answer) if answers(kind, &answer) => return Ok(answer),
        Ok(_) => "it answers another kind of event".to_string(),
        Err(e) => e.reason,
    };
    let message = format!("an answer that cannot be read: {why}");
    match kind {
        "file" => Ok(Answer::File(Err(FsError::fault(Errno::Io, message)))),
        "tool" => Ok(Answer::Tool(Err(wasiverse::Error::Invalid { message }))),
        "gate" => Ok(Answer::Gate(Err(wasiverse::Error::Invalid { message }))),
        "raw" => Ok(Answer::HostCall(None)),
        other => Err(coded_error(
            "ERR_WASIVERSE_PROTOCOL",
            format!("an answer to an event of no kind this package answers: {other:?}"),
        )),
    }
}

/// Whether `answer` is one an event of `kind` takes.
fn answers(kind: &str, answer: &Answer) -> bool {
    match answer {
        Answer::File(_) => kind == "file",
        Answer::HostCall(_) => kind == "raw",
        Answer::Gate(_) => kind == "gate",
        Answer::Tool(_) => kind == "tool",
        Answer::Timeout => matches!(kind, "gate" | "tool" | "file" | "raw"),
        Answer::Cancelled | Answer::Ended { .. } => matches!(kind, "gate" | "tool"),
        _ => false,
    }
}

/// JavaScript's answer, sent as JSON text so that nothing but what the answer holds as its own
/// reaches the addon, and no value JSON cannot carry reaches the conversion of a JavaScript value.
fn answer_json(text: &str) -> Result<Value> {
    serde_json::from_str(text)
        .map(as_javascript_numbers)
        .map_err(|e| {
            coded_error(
                "ERR_WASIVERSE_PROTOCOL",
                format!("an answer that is not JSON: {e}"),
            )
        })
}

/// Every integer past 2^53 - 1 as the float it was in JavaScript. JSON text writes such a number
/// as digits, but a JavaScript number never holds it exactly, so the answer reads it as the
/// number JavaScript had, and a count past what a number holds stays a fault. A larger count
/// comes tagged as a BigInt's digits.
fn as_javascript_numbers(v: Value) -> Value {
    match v {
        Value::Number(n) => match n.as_f64() {
            Some(f) if f.abs() > MAX_JS_SAFE_INTEGER as f64 => {
                serde_json::Number::from_f64(f).map_or(Value::Number(n), Value::Number)
            }
            _ => Value::Number(n),
        },
        Value::Array(items) => Value::Array(items.into_iter().map(as_javascript_numbers).collect()),
        Value::Object(map) => Value::Object(
            map.into_iter()
                .map(|(k, v)| (k, as_javascript_numbers(v)))
                .collect(),
        ),
        other => other,
    }
}

/// What serves a session's mounts through `serve` while a call of JavaScript's is under way.
fn server_of(env: Env, serve: JsFunction) -> options::Server {
    std::rc::Rc::new(move |mount, request| serve_by_call(&env, &serve, mount, request))
}

/// Answer a file call at a close by calling `serve` with the call as a turn's file event, and
/// reading its answer, `{ text, bytes }`, as a turn's. A call that fails, or an answer that is not a file's, is the
/// mount's fault.
fn serve_by_call(
    env: &Env,
    serve: &JsFunction,
    mount: &str,
    request: FsRequest,
) -> std::result::Result<FsReply, FsError> {
    let fault = |e: napi::Error| FsError::fault(Errno::Io, e.reason);
    let event = file_event(mount, request).into_object(env).map_err(fault)?;
    let out = serve.call(None, &[event]).map_err(fault)?;
    let out = JsObject::try_from(out).map_err(fault)?;
    let text: String = out.get_named_property("text").map_err(fault)?;
    let bytes: Option<BufferSlice<'_>> = out.get_named_property("bytes").map_err(fault)?;
    match read_answer("file", &text, bytes.as_deref()).map_err(fault)? {
        Answer::File(result) => result,
        _ => Err(FsError::fault(
            Errno::Io,
            "a mount's answer was not a file's",
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A value that steps to an error and counts its closes.
    struct Toy(Arc<std::sync::atomic::AtomicUsize>);

    impl Stepper for Toy {
        fn step_once(&mut self, _sleeps: bool) -> Result<Next> {
            Err(invalid("toy"))
        }
        fn wait_limit(&self) -> Option<std::time::Duration> {
            None
        }
        fn close_now(&mut self) -> bool {
            self.0.fetch_add(1, Ordering::SeqCst);
            true
        }
    }

    #[test]
    fn an_answer_reads_a_number_past_2_53_as_the_float_javascript_held() {
        let v = answer_json(r#"{"n": 1152921504606846976, "m": -1152921504606846976, "k": 7}"#)
            .unwrap();
        assert!(v["n"].is_f64() && v["m"].is_f64(), "{v}");
        assert_eq!(v["k"].as_u64(), Some(7));
        assert!(answer_json("{").is_err());
    }

    /// No text JavaScript sends as an answer is an error: one that cannot be read is the fault of
    /// the event that waits, so the turn goes on and nothing is left parked for good.
    #[test]
    fn an_answer_that_cannot_be_read_is_the_waiting_events_fault() {
        let huge = format!("{{\"kind\":\"file\",\"reply\":\"{}\"", "x".repeat(8 << 20));
        let garbage = [
            "",
            "not json",
            "{",
            "[]",
            "5",
            "{\"kind\":5}",
            "{\"kind\":\"nothing\"}",
            "{\"kind\":\"raw\",\"responseB64\":\"***\"}",
            "{\"kind\":\"file\",\"reply\":{\"Stat\":{\"x\\ud800\":1}}}",
            huge.as_str(),
        ];
        let other = r#"{"kind":"gate","allow":true}"#;
        for text in garbage.iter().copied().chain([other]) {
            for kind in ["file", "tool", "raw"] {
                let read = read_answer(kind, text, None);
                let faulted = match (kind, read) {
                    ("file", Ok(Answer::File(Err(e)))) => e.is_fault,
                    ("tool", Ok(Answer::Tool(Err(wasiverse::Error::Invalid { .. })))) => true,
                    ("raw", Ok(Answer::HostCall(None))) => true,
                    _ => false,
                };
                assert!(faulted, "{kind}: {}", &text[..text.len().min(60)]);
            }
        }
        for text in garbage {
            let gated = matches!(
                read_answer("gate", text, None),
                Ok(Answer::Gate(Err(wasiverse::Error::Invalid { .. })))
            );
            assert!(gated, "gate: {}", &text[..text.len().min(60)]);
        }
        assert!(matches!(
            read_answer("gate", other, None),
            Ok(Answer::Gate(Ok(true)))
        ));
        assert!(read_answer("nothing", "{}", None).is_err());
    }

    /// Bytes beside an answer are a file read's alone.
    #[test]
    fn bytes_beside_an_answer_are_a_file_read_s_or_a_host_call_s() {
        let read = read_answer("file", "", Some(&[0, 255]));
        assert!(matches!(read, Ok(Answer::File(Ok(FsReply::Bytes(b)))) if b == [0, 255]));
        let empty = read_answer("file", "", Some(&[]));
        assert!(matches!(empty, Ok(Answer::File(Ok(FsReply::Bytes(b)))) if b.is_empty()));
        assert!(matches!(
            read_answer("raw", "", Some(&[1])),
            Ok(Answer::HostCall(Some(b))) if b == [1]
        ));
        assert!(matches!(
            read_answer("gate", "", Some(&[1])),
            Ok(Answer::Gate(Err(_)))
        ));
    }

    /// A run that starts in its first step gives its start's error there, and has ended after.
    #[test]
    fn a_run_started_later_gives_its_start_s_error_at_its_first_step() {
        let run = NativeRun::later(|_| Err(invalid("the start's own")));
        assert!(run.stepped.wait_ms().is_none());
        let first = run.stepped.step_sync(true).err().unwrap();
        assert!(
            first.reason.ends_with("the start's own"),
            "{}",
            first.reason
        );
        let second = run.stepped.step_sync(true).err().unwrap();
        assert!(
            second.reason.ends_with("the run has ended"),
            "{}",
            second.reason
        );
    }

    #[test]
    fn a_close_after_the_step_looked_and_before_it_was_marked_over_is_done() {
        let closes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let stepped = Stepped::new(Toy(Arc::clone(&closes)));
        stepped.claim().unwrap();
        let _ = step_locked(&stepped.inner, true, false, &stepped.close_requested);
        stepped.close();
        assert_eq!(
            closes.load(Ordering::SeqCst),
            0,
            "a close during a step waits"
        );
        step_ended(&stepped.inner, &stepped.in_flight, &stepped.close_requested);
        assert_eq!(closes.load(Ordering::SeqCst), 1);
        assert!(stepped.inner.lock().unwrap().is_none());
    }

    #[test]
    fn a_close_the_step_could_not_do_is_done_by_the_next_use() {
        let closes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let stepped = Stepped::new(Toy(Arc::clone(&closes)));
        stepped.claim().unwrap();
        let _ = step_locked(&stepped.inner, true, false, &stepped.close_requested);
        stepped.close();
        {
            // JavaScript reads a getter at the instant the step ends.
            let _held = stepped.inner.lock().unwrap();
            step_ended(&stepped.inner, &stepped.in_flight, &stepped.close_requested);
        }
        assert_eq!(closes.load(Ordering::SeqCst), 0);
        assert!(stepped.with(|_| Ok(())).is_err(), "it reads as ended");
        assert_eq!(closes.load(Ordering::SeqCst), 1);
    }
}
