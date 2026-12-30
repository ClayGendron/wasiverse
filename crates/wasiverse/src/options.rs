#![forbid(unsafe_code)]
//! What a caller hands a run, a session, or a turn: folders and mounts, the callbacks that answer
//! the program, determinism, and limits.

use crate::error::Error;
use crate::snapshot::Snapshot;
use crate::tools::{Gate, Tool};
use std::collections::BTreeMap;
use std::fmt;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use wasiverse_core::config::Defaults;
use wasiverse_wasi_p1::{FsError, FsReply, FsRequest};

pub use wasiverse_wasi_p1::{OutputKeep, OutputStream};

/// A folder of the host the program may see at `sandbox_path`, read-only unless `writable`.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Grant {
    pub host_path: PathBuf,
    pub sandbox_path: String,
    pub writable: bool,
}

impl Grant {
    /// A read-only grant of `host_path` at `sandbox_path`.
    pub fn read_only(host_path: impl Into<PathBuf>, sandbox_path: impl Into<String>) -> Self {
        Self {
            host_path: host_path.into(),
            sandbox_path: sandbox_path.into(),
            writable: false,
        }
    }

    /// A writable grant of `host_path` at `sandbox_path`.
    pub fn writable(host_path: impl Into<PathBuf>, sandbox_path: impl Into<String>) -> Self {
        Self {
            writable: true,
            ..Self::read_only(host_path, sandbox_path)
        }
    }
}

/// A folder the program sees at `sandbox_path` that no host folder backs.
#[derive(Clone)]
#[non_exhaustive]
pub struct Mount {
    pub sandbox_path: String,
    /// Whether the program may write. A write lasts as long as the run or the session; a run that
    /// traps keeps none of its writes.
    pub writable: bool,
    pub source: MountSource,
}

impl Mount {
    /// A read-only mount of `source` at `sandbox_path`.
    pub fn read_only(source: MountSource, sandbox_path: impl Into<String>) -> Self {
        Self {
            sandbox_path: sandbox_path.into(),
            writable: false,
            source,
        }
    }

    /// A mount of `source` at `sandbox_path` that the program may write. A zip archive is
    /// read-only, and a run refuses it here.
    pub fn writable(source: MountSource, sandbox_path: impl Into<String>) -> Self {
        Self {
            writable: true,
            ..Self::read_only(source, sandbox_path)
        }
    }
}

/// Where a mount's files come from.
#[derive(Clone)]
#[non_exhaustive]
pub enum MountSource {
    /// These files, by path within the mount, held in memory. A path that ends in `/` and holds
    /// no bytes names an empty folder. A path may begin with one `/`. A run or a session refuses,
    /// before any work, a path whose file the mount would lose: an empty one, one with an empty,
    /// `.`, or `..` part, a file's that ends in `/`, one with a NUL, a backslash, or a colon, two
    /// paths of one file, and a file that another path makes a folder.
    Memory(BTreeMap<String, Vec<u8>>),
    /// The files of a zip archive on the host, read-only.
    Zip(PathBuf),
    /// The caller's own code, which answers each file operation. A run with callbacks calls it;
    /// a run stepped by hand hands each operation out as [`crate::Event::File`].
    Provider(Arc<dyn HandleFileProvider>),
}

impl fmt::Debug for MountSource {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Memory(files) => f.debug_tuple("Memory").field(&files.len()).finish(),
            Self::Zip(path) => f.debug_tuple("Zip").field(path).finish(),
            Self::Provider(_) => f.write_str("Provider(..)"),
        }
    }
}

impl fmt::Debug for Mount {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Mount")
            .field("sandbox_path", &self.sandbox_path)
            .field("writable", &self.writable)
            .field("source", &self.source)
            .finish()
    }
}

/// The caller's own file system for a mount: it answers each file operation the program makes
/// under the mount, with paths relative to it.
///
/// A test hands a provider requests it builds with their constructors, as the engine would.
///
/// ```
/// use wasiverse::{Errno, FileStat, FsError, FsReply, FsRequest, HandleFileProvider};
///
/// struct OneFile;
///
/// impl HandleFileProvider for OneFile {
///     fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
///         match request {
///             FsRequest::StatPath { path, .. } if path == "a.txt" => {
///                 Ok(FsReply::Stat(FileStat::regular(7, 5, 0)))
///             }
///             _ => Err(FsError::errno(Errno::NoEnt)),
///         }
///     }
/// }
///
/// let found = OneFile.serve(FsRequest::stat_path(0, "a.txt", true));
/// assert!(matches!(found, Ok(FsReply::Stat(stat)) if stat.size == 5));
/// let missing = OneFile.serve(FsRequest::stat_path(0, "b.txt", true));
/// assert_eq!(missing.unwrap_err().errno, Errno::NoEnt);
/// ```
pub trait HandleFileProvider: Send + Sync {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError>;

    /// Whether each open file is a copy of its own, whose bytes and details nothing changes but a
    /// write through its handle. A read may then ask for more than the program did, and the next
    /// ones never reach the provider. The libraries that serve a mount by path say so.
    #[doc(hidden)]
    fn copies_open_files(&self) -> bool {
        false
    }
}

/// The folder the program sees as `/`: a new private folder, or a folder of the host.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub enum Root {
    /// A new private folder, readable only by the current user, removed when the run or the
    /// session ends. It holds an empty `tmp` and `usr/local/lib`.
    Private,
    /// This folder of the host, writable.
    Folder(PathBuf),
}

/// Fixed clocks, a seeded random source, and stable file listings, so a run can repeat exactly.
/// The default changes nothing.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct Determinism {
    /// The key of the random source; `None` draws from the host.
    pub seed: Option<[u8; 32]>,
    /// The realtime clock's start; with `monotonic_start_ns`, either one makes the clocks
    /// virtual. `None` for both reads the host's clocks.
    pub realtime_start_ns: Option<u64>,
    pub monotonic_start_ns: Option<u64>,
    /// How far a virtual clock moves on each reading.
    pub tick_per_call_ns: u64,
    /// Whether a sleep moves a virtual clock forward rather than waiting.
    pub advance_on_poll_sleep: bool,
    /// List each folder in name order.
    pub sort_readdir: bool,
    /// Give every file the same times and owner.
    pub normalize_filestat: bool,
    /// Give every NaN a floating-point instruction makes the same bits, so a run repeats across
    /// machines. A run that asks for it uses an engine of its own, made at its first use.
    pub canonicalize_nans: bool,
}

impl Determinism {
    /// Everything fixed: the random source keyed by `seed`, virtual clocks from 2026-01-01, and
    /// stable listings and file details.
    pub fn deterministic(seed: [u8; 32]) -> Self {
        Self {
            seed: Some(seed),
            realtime_start_ns: Some(1_767_225_600_000_000_000),
            monotonic_start_ns: Some(0),
            tick_per_call_ns: 1_000,
            advance_on_poll_sleep: true,
            sort_readdir: true,
            normalize_filestat: true,
            canonicalize_nans: true,
        }
    }

    pub(crate) fn lower(&self) -> wasiverse_wasi_p1::Determinism {
        use wasiverse_wasi_p1::{ClockMode, RandomMode};
        let random = self.seed.map_or(RandomMode::Host, RandomMode::Seeded);
        let virtual_clock = self.realtime_start_ns.is_some() || self.monotonic_start_ns.is_some();
        let clocks = if virtual_clock {
            ClockMode::Virtual {
                realtime_start_ns: self.realtime_start_ns.unwrap_or(0),
                monotonic_start_ns: self.monotonic_start_ns.unwrap_or(0),
                tick_per_call_ns: self.tick_per_call_ns,
                advance_on_poll_sleep: self.advance_on_poll_sleep,
            }
        } else {
            ClockMode::Host
        };
        wasiverse_wasi_p1::Determinism {
            random,
            clocks,
            sort_readdir: self.sort_readdir,
            normalize_filestat: self.normalize_filestat,
        }
    }
}

/// One piece of a program's output, delivered as it is written. `truncated` marks the piece at
/// which the stream reached its byte limit; nothing of that stream follows it.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct OutputChunk {
    pub stream: OutputStream,
    pub data: Vec<u8>,
    pub truncated: bool,
}

/// The callback that receives output as it is written. [`OnOutput::new`] makes one.
#[derive(Clone)]
pub struct OnOutput(pub(crate) Arc<dyn Fn(&OutputChunk) + Send + Sync>);

impl OnOutput {
    /// The callback `f`.
    pub fn new(f: impl Fn(&OutputChunk) + Send + Sync + 'static) -> Self {
        Self(Arc::new(f))
    }
}

impl fmt::Debug for OnOutput {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("OnOutput(..)")
    }
}

/// The callback that answers the program's raw requests: the bytes it sent in, the bytes it
/// reads back. `None` tells the program the host failed. [`OnHostCall::new`] makes one.
#[derive(Clone)]
pub struct OnHostCall(pub(crate) Arc<OnHostCallFn>);

/// The function a [`OnHostCall`] holds.
pub(crate) type OnHostCallFn = dyn Fn(&[u8]) -> Option<Vec<u8>> + Send + Sync;

impl OnHostCall {
    /// The callback `f`.
    pub fn new(f: impl Fn(&[u8]) -> Option<Vec<u8>> + Send + Sync + 'static) -> Self {
        Self(Arc::new(f))
    }
}

impl fmt::Debug for OnHostCall {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("OnHostCall(..)")
    }
}

/// Stops a run or a turn from another thread. One handle may be given to many runs; cancelling it
/// stops each that is running and each that starts after.
#[derive(Clone, Default)]
pub struct CancelHandle(Arc<CancelState>);

/// The runs a handle stops, each by the number it was given.
type Running = Vec<(u64, wasiverse_core::step::CancelHandle)>;

#[derive(Default)]
struct CancelState {
    cancelled: AtomicBool,
    next_id: AtomicU64,
    running: Mutex<Running>,
}

impl CancelHandle {
    pub fn new() -> Self {
        Self::default()
    }

    /// Stop every run this handle was given. The run ends with `stopped` set to `"cancelled"`.
    pub fn cancel(&self) {
        self.0.cancelled.store(true, Ordering::Release);
        for (_, engine) in self.running().iter() {
            engine.cancel();
        }
    }

    pub fn is_cancelled(&self) -> bool {
        self.0.cancelled.load(Ordering::Acquire)
    }

    /// Stop every run this handle was given for a caller that leaves, by an interrupt or a
    /// cancelled task, and ends the session as a leave does: a turn whose program had already
    /// ended keeps its ending for the leave, where [`Self::cancel`] ends it `cancelled`.
    pub(crate) fn leave(&self) {
        self.0.cancelled.store(true, Ordering::Release);
        for (_, engine) in self.running().iter() {
            engine.leave();
        }
    }

    fn running(&self) -> std::sync::MutexGuard<'_, Running> {
        self.0.running.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Tie a starting run's own handle to this one, stopping it at once if this one was used.
    pub(crate) fn attach(&self, engine: wasiverse_core::step::CancelHandle) -> u64 {
        let id = self.0.next_id.fetch_add(1, Ordering::Relaxed);
        // The cancel is read under the lock. A cancel that came before it is seen here, and one
        // that comes after finds the run among those it stops.
        let mut running = self.running();
        if self.is_cancelled() {
            engine.cancel();
        }
        running.push((id, engine));
        id
    }

    pub(crate) fn detach(&self, id: u64) {
        self.running().retain(|(i, _)| *i != id);
    }
}

impl fmt::Debug for CancelHandle {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("CancelHandle")
            .field("cancelled", &self.is_cancelled())
            .finish()
    }
}

/// Where a module of the caller's own starts. A catalog program's entry is its catalog's.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
#[non_exhaustive]
pub enum Entrypoint {
    /// A command: its `_start` export.
    #[default]
    Command,
    /// A reactor: its `_initialize` export, if it has one, then its `run` export.
    Reactor,
    /// The export of this name, which takes no arguments.
    Export(String),
}

/// What a run may use and how far it may go. The default is the command's: the engine's limits,
/// no folder of the host, no standard input, and the program starting at `/`.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct RunOptions {
    /// Where a module of the caller's own starts: [`Entrypoint::Command`] by default. A
    /// catalog program refuses any other.
    pub entrypoint: Entrypoint,
    /// The program's environment.
    pub env: BTreeMap<String, String>,
    /// The bytes the program reads on standard input.
    pub stdin: Vec<u8>,
    /// Host folders the program may see.
    pub grants: Vec<Grant>,
    /// Folders no host folder backs.
    pub mounts: Vec<Mount>,
    /// A folder the program sees as `/`; `None` for none.
    pub root: Option<Root>,
    /// The folder the program starts in: an absolute path a grant or a mount serves.
    pub cwd: Option<String>,
    /// Folders Python adds to its import path, each served by a read-only grant. Python only.
    pub import_path: Vec<String>,
    /// Whether Python imports the source files beside the script it runs. Python only.
    pub local_imports: bool,
    /// The results Python sends: its last value, its displays and, with figures, each figure
    /// shown, kept in [`crate::Completed`] within `max_output_bytes` of room. Python only.
    pub results: crate::results::Results,
    /// Memory limit in bytes; `None` for none.
    pub max_memory_bytes: Option<usize>,
    /// Wall-clock limit; `None` for none.
    pub timeout: Option<Duration>,
    /// The fuel limit; `None` for none.
    pub max_fuel: Option<u64>,
    /// Bytes kept of each output stream; `None` for no limit.
    pub max_output_bytes: Option<usize>,
    /// Which bytes of a stream past `max_output_bytes` are kept: the first or the last.
    pub output_keep: OutputKeep,
    /// File calls allowed; `None` for no limit.
    pub max_file_calls: Option<u64>,
    /// Files open at once; `None` for no limit.
    pub max_open_files: Option<usize>,
    /// The largest raw request the program may send, in bytes; `None` for the engine's own.
    pub max_host_call_bytes: Option<usize>,
    /// The most bytes the memory mounts may hold together, read-only or writable: their starting
    /// files, the program's writes to them, and each compressed file of a zip mount from its open
    /// to its close. A write past it fails with EFBIG, and starting files past it are refused
    /// before any work. An open of a zip's file with no room fails with ENOMEM, and the result's
    /// file record keeps it as a fault. A zip's archive itself counts against no limit. `None`
    /// for the default: the smaller of `max_memory_bytes` and 64 MiB, so what a program stages
    /// stays within what it may use. Staged bytes are the host's memory, not the program's: a value
    /// named here is not bounded by `max_memory_bytes`. Unlike other limits, `None` is never "no
    /// bound".
    pub max_staged_bytes: Option<usize>,
    /// Answers the program's raw requests; `None` refuses them. Not with `tools`.
    pub on_host_call: Option<OnHostCall>,
    /// Whether a module of the caller's own that imports the host call may start with no
    /// `on_host_call` and no `tools`: its calls are then told there is no host. Off, such a module
    /// is refused before it starts. A catalog program's entry decides this for it.
    pub allow_host_call: bool,
    /// The tools the program may call through the tool protocol; none turns the protocol off.
    pub tools: Vec<Tool>,
    /// Allows or refuses each tool call before its tool runs; `None` allows every call.
    pub gate: Option<Gate>,
    /// Tool frames the run allows; `None` for no limit.
    pub max_tool_requests: Option<u64>,
    /// Bytes of tool requests the run allows; `None` for no limit.
    pub max_tool_request_bytes: Option<usize>,
    /// Receives output as it is written; the run still returns all of it. One that panics gets
    /// no more output, and the run goes on.
    pub on_output: Option<OnOutput>,
    /// Stops the run from another thread.
    pub cancel: Option<CancelHandle>,
    pub determinism: Determinism,
    /// A snapshot to start from. The program's catalog entry must have snapshots, and the
    /// engine refuses one another program made. A run of `js` or `perl` cannot start from one;
    /// open a session from it.
    pub snapshot: Option<Snapshot>,
    /// The largest WebAssembly file of the caller's own that `run_wasm` compiles, in bytes;
    /// `None` for no limit. Nothing stops a compile once it starts, so these two refuse a file
    /// before it does. A program of a catalog other than the built-in one is held to them too
    /// when a run is about to compile it. A built-in program is not measured.
    pub max_wasm_bytes: Option<usize>,
    /// The highest estimated compile cost one function of such a file may have; `None` for no
    /// limit. The estimate is computed from the function's shape, and its formula may change
    /// between releases. It guards against shapes known to make a compile grow far faster than
    /// the file. It does not bound a compile's time or memory.
    pub max_wasm_function_cost: Option<u64>,
}

impl Default for RunOptions {
    fn default() -> Self {
        let d = Defaults::default();
        Self {
            entrypoint: Entrypoint::Command,
            env: BTreeMap::new(),
            stdin: Vec::new(),
            grants: Vec::new(),
            mounts: Vec::new(),
            root: None,
            cwd: None,
            import_path: Vec::new(),
            local_imports: false,
            results: crate::results::Results::Off,
            max_memory_bytes: d.max_memory_bytes,
            timeout: d.timeout_s.map(Duration::from_secs_f64),
            max_fuel: d.max_fuel,
            max_output_bytes: d.max_output_bytes,
            output_keep: OutputKeep::Head,
            max_file_calls: d.max_file_calls,
            max_open_files: d.max_open_files,
            max_host_call_bytes: d.max_host_call_bytes,
            max_staged_bytes: None,
            on_host_call: None,
            allow_host_call: false,
            tools: Vec::new(),
            gate: None,
            max_tool_requests: Some(DEFAULT_TOOL_CALLS),
            max_tool_request_bytes: Some(DEFAULT_TOOL_REQUEST_BYTES),
            on_output: None,
            cancel: None,
            determinism: Determinism::default(),
            snapshot: None,
            max_wasm_bytes: Some(wasiverse_core::wasm_limits::DEFAULT_MAX_WASM_BYTES),
            max_wasm_function_cost: Some(
                wasiverse_core::wasm_limits::DEFAULT_MAX_WASM_FUNCTION_COST,
            ),
        }
    }
}

/// What a session may use and how far each turn may go. The default is a run's, with a session's
/// own bounds: it ends after 15 minutes with no turn, and has no age limit.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct SessionOptions {
    /// The program's environment.
    pub env: BTreeMap<String, String>,
    /// Host folders the program may see.
    pub grants: Vec<Grant>,
    /// Folders no host folder backs.
    pub mounts: Vec<Mount>,
    /// A folder the program sees as `/`; `None` for none.
    pub root: Option<Root>,
    /// The folder the program starts in: an absolute path a grant or a mount serves.
    pub cwd: Option<String>,
    /// Folders Python adds to its import path, each served by a read-only grant. Python only.
    pub import_path: Vec<String>,
    /// Whether Python imports the source files beside the code it runs. Python only.
    pub local_imports: bool,
    /// The results Python sends in each turn, within the turn's `max_output_bytes` of room.
    /// Python only.
    pub results: crate::results::Results,
    /// Memory limit in bytes; `None` for none.
    pub max_memory_bytes: Option<usize>,
    /// Each turn's wall-clock limit; `None` for none. A minute by default.
    pub timeout: Option<Duration>,
    /// The wall-clock limit on making a snapshot from these options; `None` for none. Ten
    /// minutes by default, since importing many packages takes longer than a turn.
    pub snapshot_timeout: Option<Duration>,
    /// Each turn's fuel limit; `None` for none.
    pub max_fuel: Option<u64>,
    /// Bytes kept of each output stream of a turn; `None` for no limit.
    pub max_output_bytes: Option<usize>,
    /// File calls allowed in a turn; `None` for no limit.
    pub max_file_calls: Option<u64>,
    /// Files open at once; `None` for no limit.
    pub max_open_files: Option<usize>,
    /// The largest raw request the program may send, in bytes; `None` for the engine's own.
    pub max_host_call_bytes: Option<usize>,
    /// The most bytes the memory mounts may hold together, read-only or writable: their starting
    /// files, the program's writes to them, and each compressed file of a zip mount from its open
    /// to its close. A write past it fails with EFBIG, and starting files past it are refused
    /// before any work. An open of a zip's file with no room fails with ENOMEM, and the result's
    /// file record keeps it as a fault. A zip's archive itself counts against no limit. `None`
    /// for the default: the smaller of `max_memory_bytes` and 64 MiB, so what a program stages
    /// stays within what it may use. Staged bytes are the host's memory, not the program's: a value
    /// named here is not bounded by `max_memory_bytes`. Unlike other limits, `None` is never "no
    /// bound".
    pub max_staged_bytes: Option<usize>,
    /// Answers the program's raw requests; `None` refuses them. Not with `tools`.
    pub on_host_call: Option<OnHostCall>,
    /// The tools the program may call in every turn; none turns the protocol off.
    pub tools: Vec<Tool>,
    /// Allows or refuses each tool call before its tool runs; `None` allows every call.
    pub gate: Option<Gate>,
    /// Tool frames each turn allows; `None` for no limit.
    pub max_tool_requests: Option<u64>,
    /// Bytes of tool requests each turn allows; `None` for no limit.
    pub max_tool_request_bytes: Option<usize>,
    pub determinism: Determinism,
    /// How long the session may go with no turn before it ends; `None` for no bound.
    pub idle_timeout: Option<Duration>,
    /// How long the session may live from its opening; `None` for no bound.
    pub lifetime: Option<Duration>,
    /// How long the program's own shutdown may take at a close.
    pub shutdown_timeout: Duration,
    /// A snapshot to start from: the session is a fork of the session that made it.
    pub snapshot: Option<Snapshot>,
}

/// The staged-bytes default's ceiling.
const STAGED_CEILING: usize = 64 << 20;

/// The bytes the memory mounts may hold together: `max_staged_bytes`, or the smaller of the
/// memory limit and 64 MiB.
fn staged_bytes_limit(max_staged_bytes: Option<usize>, max_memory_bytes: Option<usize>) -> usize {
    max_staged_bytes
        .unwrap_or_else(|| max_memory_bytes.map_or(STAGED_CEILING, |m| m.min(STAGED_CEILING)))
}

impl RunOptions {
    /// The bytes the run's memory mounts may hold together, the default resolved.
    pub fn staged_bytes_limit(&self) -> usize {
        staged_bytes_limit(self.max_staged_bytes, self.max_memory_bytes)
    }
}

/// How long making a snapshot may take when its options name no other limit.
const SNAPSHOT_DEADLINE: Duration = Duration::from_secs(600);

impl SessionOptions {
    /// The bytes the session's memory mounts may hold together, the default resolved.
    pub fn staged_bytes_limit(&self) -> usize {
        staged_bytes_limit(self.max_staged_bytes, self.max_memory_bytes)
    }
}

impl Default for SessionOptions {
    fn default() -> Self {
        let d = Defaults::default();
        Self {
            env: BTreeMap::new(),
            grants: Vec::new(),
            mounts: Vec::new(),
            root: None,
            cwd: None,
            import_path: Vec::new(),
            local_imports: false,
            results: crate::results::Results::Off,
            max_memory_bytes: d.max_memory_bytes,
            timeout: d.timeout_s.map(Duration::from_secs_f64),
            snapshot_timeout: Some(SNAPSHOT_DEADLINE),
            max_fuel: d.max_fuel,
            max_output_bytes: d.max_output_bytes,
            max_file_calls: d.max_file_calls,
            max_open_files: d.max_open_files,
            max_host_call_bytes: d.max_host_call_bytes,
            max_staged_bytes: None,
            on_host_call: None,
            tools: Vec::new(),
            gate: None,
            max_tool_requests: Some(DEFAULT_TOOL_CALLS),
            max_tool_request_bytes: Some(DEFAULT_TOOL_REQUEST_BYTES),
            determinism: Determinism::default(),
            idle_timeout: d.session_idle_s.map(Duration::from_secs_f64),
            lifetime: d.session_lifetime_s.map(Duration::from_secs_f64),
            shutdown_timeout: Duration::from_secs_f64(d.session_shutdown_s),
            snapshot: None,
        }
    }
}

/// One turn's own input and limits. A limit left `None` is the session's; `Some(None)` lifts it
/// for this turn.
#[derive(Debug, Clone, Default)]
#[non_exhaustive]
pub struct TurnOptions {
    /// The bytes the turn reads on standard input.
    pub stdin: Vec<u8>,
    pub timeout: Option<Option<Duration>>,
    pub max_fuel: Option<Option<u64>>,
    pub max_output_bytes: Option<Option<usize>>,
    /// Which bytes of a stream past its limit are kept: the first or the last.
    pub output_keep: OutputKeep,
    /// Receives the turn's output as it is written.
    pub on_output: Option<OnOutput>,
    /// Stops the turn from another thread, or before its code runs if it is cancelled already.
    /// A turn a cancel stopped ends the session, as any stopped turn does.
    pub cancel: Option<CancelHandle>,
}

impl TurnOptions {
    /// This turn's time limit, in place of the session's.
    pub fn timeout(mut self, limit: Duration) -> Self {
        self.timeout = Some(Some(limit));
        self
    }

    /// No time limit for this turn, whatever the session's is.
    pub fn no_timeout(mut self) -> Self {
        self.timeout = Some(None);
        self
    }

    /// This turn's fuel limit, in place of the session's.
    pub fn max_fuel(mut self, limit: u64) -> Self {
        self.max_fuel = Some(Some(limit));
        self
    }

    /// No fuel limit for this turn, whatever the session's is.
    pub fn no_max_fuel(mut self) -> Self {
        self.max_fuel = Some(None);
        self
    }

    /// The bytes kept of each output stream of this turn, in place of the session's.
    pub fn max_output_bytes(mut self, limit: usize) -> Self {
        self.max_output_bytes = Some(Some(limit));
        self
    }

    /// No limit on the bytes kept of this turn's output, whatever the session's is.
    pub fn no_max_output_bytes(mut self) -> Self {
        self.max_output_bytes = Some(None);
        self
    }
}

/// The tool frames a run or a turn allows by default.
pub(crate) const DEFAULT_TOOL_CALLS: u64 = 1_000;
/// The bytes of tool requests a run or a turn allows by default.
pub(crate) const DEFAULT_TOOL_REQUEST_BYTES: usize = 16 << 20;

/// The tools and the gate a run or a session serves, checked: no tools with a raw host, no gate
/// without tools, and no two tools of one name.
pub(crate) fn check_tools(
    tools: &[Tool],
    gate: Option<&Gate>,
    host: Option<&OnHostCall>,
) -> Result<(), Error> {
    if tools.is_empty() {
        if gate.is_some() {
            return Err(invalid("gate requires tools"));
        }
        return Ok(());
    }
    if host.is_some() {
        return Err(invalid("tools and on_host_call cannot be passed together"));
    }
    for (i, t) in tools.iter().enumerate() {
        if tools[..i].iter().any(|o| o.name() == t.name()) {
            return Err(invalid(format!(
                "tools[{i}]: duplicate tool name '{}'",
                t.name()
            )));
        }
    }
    Ok(())
}

/// The most memory a 32-bit module can address: 4 GiB.
const MAX_MEMORY_BYTES: u64 = 4 << 30;

/// The limits of a run, a session or a turn that cannot hold at some values: a memory or open
/// files bound of zero, memory past what the module can address, and a time bound of zero. A
/// lifted limit (`None`) holds.
#[derive(Debug, Clone, Copy, Default)]
pub(crate) struct Limits {
    pub(crate) max_memory_bytes: Option<usize>,
    pub(crate) max_open_files: Option<usize>,
    pub(crate) timeout: Option<Duration>,
    pub(crate) idle_timeout: Option<Duration>,
    pub(crate) lifetime: Option<Duration>,
}

impl Limits {
    pub(crate) fn of_run(opts: &RunOptions) -> Self {
        Self {
            max_memory_bytes: opts.max_memory_bytes,
            max_open_files: opts.max_open_files,
            timeout: opts.timeout,
            ..Self::default()
        }
    }

    pub(crate) fn of_session(opts: &SessionOptions) -> Self {
        Self {
            max_memory_bytes: opts.max_memory_bytes,
            max_open_files: opts.max_open_files,
            timeout: opts.timeout,
            idle_timeout: opts.idle_timeout,
            lifetime: opts.lifetime,
        }
    }

    /// Refuse a limit that cannot hold, the first in the order the fields are listed.
    pub(crate) fn check(&self) -> Result<(), Error> {
        let positive =
            |name: &str| invalid(format!("{name} must be positive, or None for no limit"));
        if self.max_memory_bytes == Some(0) {
            return Err(positive("max_memory_bytes"));
        }
        if self
            .max_memory_bytes
            .is_some_and(|m| u64::try_from(m).map_or(true, |m| m > MAX_MEMORY_BYTES))
        {
            return Err(invalid(format!(
                "max_memory_bytes cannot exceed 4 GiB ({MAX_MEMORY_BYTES})"
            )));
        }
        if self.max_open_files == Some(0) {
            return Err(positive("max_open_files"));
        }
        if self.timeout.is_some_and(|d| d.is_zero()) {
            return Err(positive("timeout"));
        }
        if self.idle_timeout.is_some_and(|d| d.is_zero()) {
            return Err(positive("idle_timeout"));
        }
        if self.lifetime.is_some_and(|d| d.is_zero()) {
            return Err(positive("lifetime"));
        }
        Ok(())
    }
}

/// A refusal of an argument, with the message the caller reads.
pub(crate) fn invalid(message: impl Into<String>) -> Error {
    Error::Invalid {
        message: message.into(),
    }
}

/// A refusal of a call that came at the wrong moment, with the message the caller reads.
pub(crate) fn invalid_state(message: impl Into<String>) -> Error {
    Error::InvalidState {
        message: message.into(),
    }
}

#[cfg(test)]
mod staged_bytes {
    use super::*;

    #[test]
    fn the_staged_bytes_default_is_the_smaller_of_the_memory_limit_and_64_mib() {
        let small = RunOptions {
            max_memory_bytes: Some(64 * 1024),
            ..RunOptions::default()
        };
        assert_eq!(small.staged_bytes_limit(), 64 * 1024);
        assert_eq!(RunOptions::default().staged_bytes_limit(), 64 << 20);
        let unlimited = RunOptions {
            max_memory_bytes: None,
            ..RunOptions::default()
        };
        assert_eq!(unlimited.staged_bytes_limit(), 64 << 20);
        let named = RunOptions {
            max_staged_bytes: Some(10),
            ..RunOptions::default()
        };
        assert_eq!(named.staged_bytes_limit(), 10);
        assert_eq!(SessionOptions::default().staged_bytes_limit(), 64 << 20);
        assert_eq!(RunOptions::default().max_staged_bytes, None);
    }
}

#[cfg(test)]
mod defaults {
    use super::*;

    #[test]
    fn a_run_that_names_no_limit_gets_these() {
        let d = RunOptions::default();
        assert_eq!(d.max_memory_bytes, Some(1 << 30));
        assert_eq!(d.timeout, Some(Duration::from_secs(60)));
        assert_eq!(d.max_fuel, None);
        assert_eq!(d.max_output_bytes, Some(16 << 20));
        assert_eq!(d.max_file_calls, Some(10_000));
        assert_eq!(d.max_open_files, Some(1_024));
        assert_eq!(d.max_host_call_bytes, Some(1 << 20));
        assert_eq!(d.max_tool_requests, Some(1_000));
        assert_eq!(d.max_tool_request_bytes, Some(16 << 20));
        assert_eq!(d.max_staged_bytes, None);
    }

    #[test]
    fn a_session_that_names_no_limit_gets_a_runs_and_its_own_bounds() {
        let (d, run) = (SessionOptions::default(), RunOptions::default());
        assert_eq!(d.max_memory_bytes, run.max_memory_bytes);
        assert_eq!(d.timeout, run.timeout);
        assert_eq!(d.snapshot_timeout, Some(Duration::from_secs(600)));
        assert_eq!(d.max_fuel, run.max_fuel);
        assert_eq!(d.max_output_bytes, run.max_output_bytes);
        assert_eq!(d.max_file_calls, run.max_file_calls);
        assert_eq!(d.max_open_files, run.max_open_files);
        assert_eq!(d.max_host_call_bytes, run.max_host_call_bytes);
        assert_eq!(d.max_tool_requests, run.max_tool_requests);
        assert_eq!(d.max_tool_request_bytes, run.max_tool_request_bytes);
        assert_eq!(d.idle_timeout, Some(Duration::from_secs(900)));
        assert_eq!(d.lifetime, None);
        assert_eq!(d.shutdown_timeout, Duration::from_secs(5));
    }
}

#[cfg(test)]
mod cancels {
    use super::*;

    const LOOPS: &str = r#"(module (memory (export "memory") 1)
        (func (export "_start") (loop $on (br $on))))"#;

    /// The run is added under the same lock the cancel reads the runs under, so the cancel
    /// finds the run there or the run finds the cancel. The lock is held here as a cancel that
    /// has found no run yet holds it.
    #[test]
    fn a_cancel_that_lands_as_a_run_starts_stops_the_run() {
        let handle = CancelHandle::new();
        let opts = RunOptions {
            cancel: Some(handle.clone()),
            timeout: Some(Duration::from_secs(10)),
            ..RunOptions::default()
        };
        let no_run_yet = handle.running();
        let run = std::thread::spawn(move || {
            let store = tempfile::TempDir::new().unwrap();
            crate::Wasiverse::with_options(crate::WasiverseOptions {
                store: Some(store.path().to_path_buf()),
                ..crate::WasiverseOptions::default()
            })
            .and_then(|wv| wv.run_wasm(&wat::parse_str(LOOPS).unwrap(), &[], opts))
        });
        while handle.0.next_id.load(Ordering::Relaxed) == 0 {
            std::thread::yield_now();
        }
        // Long enough for a start that reads the cancel before it takes the lock to read it.
        std::thread::sleep(Duration::from_millis(50));
        handle.0.cancelled.store(true, Ordering::Release);
        drop(no_run_yet);
        let done = run.join().expect("the run's thread ended").unwrap();
        assert_eq!(done.stopped, Some(crate::StopReason::Cancelled));
    }
}
