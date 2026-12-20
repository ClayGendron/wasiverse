#![deny(unsafe_code)]
//! The options JavaScript passes, read into the library's. JavaScript keeps the caller's
//! functions: a tool, the gate, a raw host, a mount it serves, and the output callbacks each
//! stand here for a function the JavaScript layer calls when the run hands out the event.

use crate::convert::{
    b64_decode, duration_of_ms, invalid, limit, limit_usize, millis, text, u64_of,
};
use serde_json::Value;
use std::cell::RefCell;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::rc::Rc;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;
use wasiverse::results::Results;
use wasiverse::tools::{Gate, Tool, Value as ToolValue};
use wasiverse::{
    Determinism, Entrypoint, Errno, FsError, FsReply, FsRequest, Grant, HandleFileProvider, Mount,
    MountSource, OnHostCall, OnOutput, OutputKeep, Root, RunOptions, SessionOptions, TurnOptions,
};

/// A mount JavaScript serves. A stepped run hands each operation out as an event. A session's
/// shutdown calls this instead, on the thread that closes it. A `close()` from JavaScript sets
/// the function that serves its own session's mounts for as long as it runs. A drop at a
/// garbage collection or at the environment's end has no such function, since JavaScript cannot
/// be called there, and each operation fails with ENOSYS.
struct ServedByJavaScript {
    mount: String,
    owner: u64,
}

impl HandleFileProvider for ServedByJavaScript {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let server = SERVERS.with(|s| {
            let s = s.borrow();
            s.iter()
                .rev()
                .find(|(owner, _)| *owner == self.owner)
                .map(|(_, f)| Rc::clone(f))
        });
        match server {
            Some(serve) => serve(&self.mount, request),
            None => Err(FsError::errno(Errno::NoSys)),
        }
    }
}

/// What serves a session's mounts during its close: the mount's `sandboxPath` and the request.
pub type Server = Rc<dyn Fn(&str, FsRequest) -> Result<FsReply, FsError>>;

thread_local! {
    /// The servers of the closes under way on this thread, the innermost last. Each is found by
    /// its session's own number, so a close inside another serves only its own mounts.
    static SERVERS: RefCell<Vec<(u64, Server)>> = const { RefCell::new(Vec::new()) };
}

static NEXT_OWNER: AtomicU64 = AtomicU64::new(1);

/// A number no other session's mounts have.
pub fn new_owner() -> u64 {
    NEXT_OWNER.fetch_add(1, Ordering::Relaxed)
}

/// Run `f` with `server` serving the mounts of session `owner` on this thread, and no longer.
pub fn serving<R>(owner: u64, server: Server, f: impl FnOnce() -> R) -> R {
    struct Pop;
    impl Drop for Pop {
        fn drop(&mut self) {
            SERVERS.with(|s| s.borrow_mut().pop());
        }
    }
    SERVERS.with(|s| s.borrow_mut().push((owner, server)));
    let _pop = Pop;
    f()
}

/// Everything a run and a session share, read from `o`.
struct Shared {
    env: BTreeMap<String, String>,
    grants: Vec<Grant>,
    mounts: Vec<Mount>,
    max_staged_bytes: Option<usize>,
    root: Option<Root>,
    cwd: Option<String>,
    import_path: Vec<String>,
    local_imports: bool,
    host: Option<OnHostCall>,
    tools: Vec<Tool>,
    gate: Option<Gate>,
    determinism: Determinism,
    results: Results,
}

fn shared(o: &Value, owner: u64) -> napi::Result<Shared> {
    let env = match o.get("env") {
        None | Some(Value::Null) => BTreeMap::new(),
        Some(v) => serde_json::from_value(v.clone())
            .map_err(|_| invalid("env must be an object of strings"))?,
    };
    let mounts = mounts(o, owner)?;
    let max_staged_bytes = limit_usize(o, "maxStagedBytes", None)?;
    let tools = tools(o)?;
    let gate = o
        .get("gate")
        .and_then(Value::as_bool)
        .unwrap_or(false)
        .then(|| Gate::new(|_| Ok(true)));
    let host = o
        .get("onHostCall")
        .and_then(Value::as_bool)
        .unwrap_or(false)
        .then(|| OnHostCall::new(|_| None));
    Ok(Shared {
        env,
        grants: grants(o)?,
        mounts,
        max_staged_bytes,
        root: match o.get("root") {
            None | Some(Value::Null) | Some(Value::Bool(false)) => None,
            Some(Value::Bool(true)) => Some(Root::Private),
            Some(Value::String(path)) => Some(Root::Folder(PathBuf::from(path))),
            Some(_) => {
                return Err(invalid(
                    "root must be true, false, null, or a folder's path",
                ));
            }
        },
        cwd: text(o, "cwd").map(str::to_string),
        import_path: strings(o, "importPath")?,
        local_imports: o
            .get("localImports")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        host,
        tools,
        gate,
        determinism: determinism(o.get("determinism"))?,
        results: results(o)?,
    })
}

/// Python's results: `results: true` for its last value and each `display()`, and `figures: true`
/// with it for each figure shown too.
fn results(o: &Value) -> napi::Result<Results> {
    let flag = |name: &str| match o.get(name) {
        None | Some(Value::Null) => Ok(false),
        Some(Value::Bool(b)) => Ok(*b),
        Some(_) => Err(invalid(format!("{name} must be true or false"))),
    };
    match (flag("results")?, flag("figures")?) {
        (false, false) => Ok(Results::Off),
        (true, false) => Ok(Results::Values),
        (true, true) => Ok(Results::Figures),
        (false, true) => Err(invalid(
            "figures without results sends nothing: pass results: true too",
        )),
    }
}

fn strings(o: &Value, field: &str) -> napi::Result<Vec<String>> {
    match o.get(field) {
        None | Some(Value::Null) => Ok(Vec::new()),
        Some(v) => serde_json::from_value(v.clone())
            .map_err(|_| invalid(format!("{field} must be an array of strings"))),
    }
}

fn grants(o: &Value) -> napi::Result<Vec<Grant>> {
    let Some(list) = o.get("grants").and_then(Value::as_array) else {
        return Ok(Vec::new());
    };
    list.iter()
        .enumerate()
        .map(|(i, g)| {
            let host = text(g, "hostPath");
            let sandbox = text(g, "sandboxPath");
            let (Some(host), Some(sandbox)) = (host, sandbox) else {
                return Err(invalid(format!(
                    "grants[{i}] needs hostPath and sandboxPath strings"
                )));
            };
            let mut grant = Grant::read_only(PathBuf::from(host), sandbox);
            grant.writable = g.get("writable").and_then(Value::as_bool).unwrap_or(false);
            Ok(grant)
        })
        .collect()
}

/// The mounts, those JavaScript serves belonging to `owner`. What the writable ones hold is
/// bounded by the run's `maxStagedBytes`.
fn mounts(o: &Value, owner: u64) -> napi::Result<Vec<Mount>> {
    let Some(list) = o.get("mounts").and_then(Value::as_array) else {
        return Ok(Vec::new());
    };
    let mut out = Vec::with_capacity(list.len());
    for m in list {
        let sandbox_path = text(m, "sandboxPath").unwrap_or_default().to_string();
        let writable = m.get("writable").and_then(Value::as_bool).unwrap_or(false);
        let source = match text(m, "kind") {
            Some("memory") => {
                let mut files = BTreeMap::new();
                for dir in strings(m, "dirs")? {
                    files.insert(format!("{}/", dir.trim_end_matches('/')), Vec::new());
                }
                if let Some(entries) = m.get("files").and_then(Value::as_array) {
                    for e in entries {
                        let (Some(rel), Some(b64)) = (
                            e.get(0).and_then(Value::as_str),
                            e.get(1).and_then(Value::as_str),
                        ) else {
                            return Err(invalid("a memory mount's files are [path, bytes] pairs"));
                        };
                        files.insert(rel.to_string(), b64_decode(b64)?);
                    }
                }
                MountSource::Memory(files)
            }
            Some("served") => MountSource::Provider(Arc::new(ServedByJavaScript {
                mount: sandbox_path.clone(),
                owner,
            })),
            _ => return Err(invalid(format!("mount '{sandbox_path}' has no kind"))),
        };
        out.push(if writable {
            Mount::writable(source, sandbox_path)
        } else {
            Mount::read_only(source, sandbox_path)
        });
    }
    Ok(out)
}

/// A schema JavaScript wrote as JSON text, read with its keys in the order it wrote them.
fn schema(t: &Value, field: &str, name: &str) -> napi::Result<Option<ToolValue>> {
    text(t, field)
        .map(|json| ToolValue::parse(json).map_err(|e| invalid(format!("{name}: {field}: {e}"))))
        .transpose()
}

fn tools(o: &Value) -> napi::Result<Vec<Tool>> {
    let Some(list) = o.get("tools").and_then(Value::as_array) else {
        return Ok(Vec::new());
    };
    list.iter()
        .map(|t| {
            let name = text(t, "name").unwrap_or_default();
            let input = schema(t, "inputSchemaJson", name)?.unwrap_or(ToolValue::Null);
            let mut b = Tool::builder(
                name,
                text(t, "description").unwrap_or_default(),
                input,
                |_| {
                    Err(wasiverse::Error::Invalid {
                        message: "a JavaScript tool is called by the JavaScript layer".into(),
                    })
                },
            );
            if let Some(out) = schema(t, "outputSchemaJson", name)? {
                b = b.output_schema(out);
            }
            if let Some(ms) = t.get("timeoutMs").filter(|v| !v.is_null()) {
                match ms.as_f64() {
                    Some(ms) if ms.is_finite() && ms > 0.0 => {
                        b = b.timeout(duration_of_ms(&format!("{name}: timeoutMs"), ms)?);
                    }
                    _ => {
                        return Err(invalid(format!(
                            "{name}: timeoutMs must be a positive number"
                        )));
                    }
                }
            }
            let flag = |f: &str| t.get(f).and_then(Value::as_bool).unwrap_or(false);
            b.validates_input(flag("validatesInput"))
                .read_only(flag("readOnly"))
                .destructive(flag("destructive"))
                .idempotent(flag("idempotent"))
                .open_world(flag("openWorld"))
                .build()
                .map_err(crate::convert::lib_err)
        })
        .collect()
}

/// The determinism fields, each as the library's field of the same name; one left out is the
/// library's default.
fn determinism(d: Option<&Value>) -> napi::Result<Determinism> {
    let d0 = Determinism::default();
    let Some(d) = d.filter(|d| d.is_object()) else {
        return Ok(d0);
    };
    let flag = |f: &str, default: bool| match d.get(f) {
        None | Some(Value::Null) => Ok(default),
        Some(Value::Bool(b)) => Ok(*b),
        Some(_) => Err(invalid(format!("determinism.{f} must be true or false"))),
    };
    let ns = |f: &str| match d.get(f).filter(|v| !v.is_null()) {
        Some(v) => u64_of(v, &format!("determinism.{f}")).map(Some),
        None => Ok(None),
    };
    let mut fixed = Determinism::default();
    fixed.seed = text(d, "seed").map(seed).transpose()?;
    fixed.realtime_start_ns = ns("realtimeStartNs")?;
    fixed.monotonic_start_ns = ns("monotonicStartNs")?;
    fixed.tick_per_call_ns = ns("tickPerCallNs")?.unwrap_or(d0.tick_per_call_ns);
    fixed.advance_on_poll_sleep = flag("advanceOnPollSleep", d0.advance_on_poll_sleep)?;
    fixed.sort_readdir = flag("sortReaddir", d0.sort_readdir)?;
    fixed.normalize_filestat = flag("normalizeFilestat", d0.normalize_filestat)?;
    fixed.canonicalize_nans = flag("canonicalizeNans", d0.canonicalize_nans)?;
    Ok(fixed)
}

/// The library's deterministic preset for `seed_hex`, as JavaScript's determinism fields; the
/// clock's values are decimal text, since they pass 2^53.
pub fn deterministic(seed_hex: &str) -> napi::Result<Value> {
    let d = Determinism::deterministic(seed(seed_hex)?);
    let text_of = |n: Option<u64>| n.map(|n| n.to_string());
    Ok(serde_json::json!({
        "seed": seed_hex,
        "realtimeStartNs": text_of(d.realtime_start_ns),
        "monotonicStartNs": text_of(d.monotonic_start_ns),
        "tickPerCallNs": d.tick_per_call_ns.to_string(),
        "advanceOnPollSleep": d.advance_on_poll_sleep,
        "sortReaddir": d.sort_readdir,
        "normalizeFilestat": d.normalize_filestat,
        "canonicalizeNans": d.canonicalize_nans,
    }))
}

fn seed(hex: &str) -> napi::Result<[u8; 32]> {
    let bad = || invalid("determinism.seed must be 32 bytes");
    if hex.len() != 64 || !hex.is_ascii() {
        return Err(bad());
    }
    let mut out = [0u8; 32];
    for (i, byte) in out.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&hex[i * 2..i * 2 + 2], 16).map_err(|_| bad())?;
    }
    Ok(out)
}

fn keep(o: &Value) -> napi::Result<OutputKeep> {
    match text(o, "outputKeep").unwrap_or("head") {
        "head" => Ok(OutputKeep::Head),
        "tail" => Ok(OutputKeep::Tail),
        other => Err(invalid(format!("invalid outputKeep '{other}'"))),
    }
}

fn stdin(o: &Value) -> napi::Result<Vec<u8>> {
    text(o, "stdinB64").map_or(Ok(Vec::new()), b64_decode)
}

fn streams(o: &Value) -> Option<OnOutput> {
    o.get("streamOutput")
        .and_then(Value::as_bool)
        .unwrap_or(false)
        .then(|| OnOutput::new(|_| {}))
}

/// The bytes the writable mounts of a run or a session with options `o` may hold together, the
/// library's default resolved: the mounts JavaScript serves count against the same bound.
pub fn staged_bytes_limit(o: &Value) -> napi::Result<usize> {
    let d = RunOptions::default();
    let mut opts = RunOptions::default();
    opts.max_staged_bytes = limit_usize(o, "maxStagedBytes", None)?;
    opts.max_memory_bytes = limit_usize(o, "maxMemoryBytes", d.max_memory_bytes)?;
    Ok(opts.staged_bytes_limit())
}

/// A run's options.
pub fn run_options(o: &Value) -> napi::Result<RunOptions> {
    let d = RunOptions::default();
    let s = shared(o, 0)?;
    let mut opts = RunOptions::default();
    opts.entrypoint = match text(o, "entrypoint") {
        None | Some("command") => Entrypoint::Command,
        Some("reactor") => Entrypoint::Reactor,
        Some(name) => Entrypoint::Export(name.to_string()),
    };
    opts.env = s.env;
    opts.stdin = stdin(o)?;
    opts.grants = s.grants;
    opts.mounts = s.mounts;
    opts.root = s.root;
    opts.cwd = s.cwd;
    opts.import_path = s.import_path;
    opts.local_imports = s.local_imports;
    opts.max_memory_bytes = limit_usize(o, "maxMemoryBytes", d.max_memory_bytes)?;
    opts.timeout = millis(o, "timeoutMs", d.timeout)?;
    opts.max_fuel = limit(o, "maxFuel", d.max_fuel)?;
    opts.max_output_bytes = limit_usize(o, "maxOutputBytes", d.max_output_bytes)?;
    opts.output_keep = keep(o)?;
    opts.max_file_calls = limit(o, "maxFileCalls", d.max_file_calls)?;
    opts.max_open_files = limit_usize(o, "maxOpenFiles", d.max_open_files)?;
    opts.max_host_call_bytes = limit_usize(o, "maxHostCallBytes", d.max_host_call_bytes)?;
    opts.max_staged_bytes = s.max_staged_bytes;
    opts.on_host_call = s.host;
    opts.tools = s.tools;
    opts.gate = s.gate;
    opts.max_tool_requests = limit(o, "maxToolRequests", d.max_tool_requests)?;
    opts.max_tool_request_bytes = limit_usize(o, "maxToolRequestBytes", d.max_tool_request_bytes)?;
    opts.on_output = streams(o);
    opts.determinism = s.determinism;
    opts.results = s.results;
    opts.allow_host_call = match o.get("allowHostCall") {
        None | Some(Value::Null) => d.allow_host_call,
        Some(Value::Bool(b)) => *b,
        Some(_) => return Err(invalid("allowHostCall must be true or false")),
    };
    opts.max_wasm_bytes = limit_usize(o, "maxWasmBytes", d.max_wasm_bytes)?;
    opts.max_wasm_function_cost = limit(o, "maxWasmFunctionCost", d.max_wasm_function_cost)?;
    Ok(opts)
}

/// A session's options, its served mounts belonging to `owner`; 0 belongs to no session whose
/// close serves them.
pub fn session_options(o: &Value, owner: u64) -> napi::Result<SessionOptions> {
    let d = SessionOptions::default();
    let s = shared(o, owner)?;
    let shutdown_timeout = match o.get("shutdownTimeoutMs") {
        None => d.shutdown_timeout,
        Some(v) => match v.as_f64() {
            Some(ms) if ms.is_finite() && ms >= 0.0 => duration_of_ms("shutdownTimeoutMs", ms)?,
            _ => return Err(invalid("shutdownTimeoutMs must be finite and not negative")),
        },
    };
    let mut opts = SessionOptions::default();
    opts.env = s.env;
    opts.grants = s.grants;
    opts.mounts = s.mounts;
    opts.root = s.root;
    opts.cwd = s.cwd;
    opts.import_path = s.import_path;
    opts.local_imports = s.local_imports;
    opts.max_memory_bytes = limit_usize(o, "maxMemoryBytes", d.max_memory_bytes)?;
    // One option limits each turn and the making of a snapshot alike. Left out, each has its
    // own default.
    if let Some(named) = timeout_named(o)? {
        opts.timeout = named;
        opts.snapshot_timeout = named;
    }
    opts.max_fuel = limit(o, "maxFuel", d.max_fuel)?;
    opts.max_output_bytes = limit_usize(o, "maxOutputBytes", d.max_output_bytes)?;
    opts.max_file_calls = limit(o, "maxFileCalls", d.max_file_calls)?;
    opts.max_open_files = limit_usize(o, "maxOpenFiles", d.max_open_files)?;
    opts.max_host_call_bytes = limit_usize(o, "maxHostCallBytes", d.max_host_call_bytes)?;
    opts.max_staged_bytes = s.max_staged_bytes;
    opts.on_host_call = s.host;
    opts.tools = s.tools;
    opts.gate = s.gate;
    opts.max_tool_requests = limit(o, "maxToolRequests", d.max_tool_requests)?;
    opts.max_tool_request_bytes = limit_usize(o, "maxToolRequestBytes", d.max_tool_request_bytes)?;
    opts.determinism = s.determinism;
    opts.results = s.results;
    opts.idle_timeout = millis(o, "idleTimeoutMs", d.idle_timeout)?;
    opts.lifetime = millis(o, "lifetimeMs", d.lifetime)?;
    opts.shutdown_timeout = shutdown_timeout;
    Ok(opts)
}

/// A timeout as the caller left it, for a session or a turn: a field left out names none,
/// `null` lifts it, and a value sets it.
fn timeout_named(o: &Value) -> napi::Result<Option<Option<Duration>>> {
    match o.get("timeoutMs") {
        None => Ok(None),
        Some(Value::Null) => Ok(Some(None)),
        Some(_) => Ok(Some(millis(o, "timeoutMs", None)?)),
    }
}

/// The time making a snapshot with these session options may take, in milliseconds; `None`
/// for no bound.
pub fn snapshot_deadline_ms(o: &Value) -> napi::Result<Option<f64>> {
    let opts = session_options(o, 0)?;
    Ok(opts.snapshot_timeout.map(|d| d.as_secs_f64() * 1000.0))
}

/// A turn's options: a limit left out is the session's, and `null` lifts it for this turn.
pub fn turn_options(o: &Value) -> napi::Result<TurnOptions> {
    let lifted = |field: &str| o.get(field).map(|v| v.is_null());
    let mut turn = TurnOptions::default();
    turn.stdin = stdin(o)?;
    turn.timeout = timeout_named(o)?;
    turn.max_fuel = match lifted("maxFuel") {
        None => None,
        Some(_) => Some(limit(o, "maxFuel", None)?),
    };
    turn.max_output_bytes = match lifted("maxOutputBytes") {
        None => None,
        Some(_) => Some(limit_usize(o, "maxOutputBytes", None)?),
    };
    turn.output_keep = keep(o)?;
    turn.on_output = streams(o);
    Ok(turn)
}
