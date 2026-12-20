#![forbid(unsafe_code)]
//! Rust conformance driver: compiles `.wat` fixtures into `.wasm` at runtime and runs
//! `conformance/cases.json` through the `wasiverse` library's front door, `run_wasm`, for the
//! four-host byte and fuel parity checks.

use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use wasiverse::tools::ToolRecord;
use wasiverse::{
    Cache, CancelHandle, Determinism, Error, Grant, HandleFileProvider, Mount, MountSource,
    OnHostCall, OnOutput, OutputKeep, RunOptions, Wasiverse, WasiverseOptions,
};
#[path = "../conformance_tools.rs"]
mod conformance_tools;

use conformance_tools::{GateCase, named_gate, named_tools};
use wasiverse_wasi_p1::{Errno, FileStat, FileType, FsError, FsReply, FsRequest, WriteTarget};

#[derive(Deserialize)]
struct Suite {
    cases: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    id: String,
    fixture: String,
    #[serde(default)]
    args: Vec<String>,
    #[serde(default)]
    env: BTreeMap<String, String>,
    stdin_b64: Option<String>,
    max_fuel: Option<u64>,
    max_memory_bytes: Option<usize>,
    max_output_bytes: Option<usize>,
    output_keep: Option<String>,
    max_file_calls: Option<u64>,
    cwd: Option<String>,
    max_host_call_bytes: Option<usize>,
    #[serde(default)]
    stream_output: bool,
    #[serde(default)]
    pre_cancel: bool,
    determinism: Option<DetSpec>,
    #[serde(default)]
    mounts: Vec<MountCase>,
    #[serde(default)]
    grants: Vec<MountCase>,
    host_door: Option<DoorCase>,
    #[serde(default)]
    tools: bool,
    gate: Option<GateCase>,
    max_tool_requests: Option<u64>,
    max_tool_request_bytes: Option<usize>,
}

/// A tool record as every host writes it, without the faults, whose words are each host's.
fn record_row(record: &ToolRecord) -> Value {
    let outcomes: Vec<Value> = record
        .outcomes
        .iter()
        .map(|o| {
            json!([
                o.seq,
                o.op,
                o.tool,
                o.outcome,
                o.message,
                o.request_bytes,
                o.response_bytes,
                o.abandoned
            ])
        })
        .collect();
    json!({
        "requests": record.requests,
        "unlisted": record.unlisted,
        "abandoned": record.abandoned,
        "outcomes": outcomes,
    })
}

#[derive(Deserialize)]
struct DetSpec {
    /// The library's deterministic preset, keyed by this seed: the other fields are not read.
    preset: Option<String>,
    seed_hex: Option<String>,
    #[serde(default)]
    virtual_clock: bool,
    realtime_start_ns: Option<u64>,
    monotonic_start_ns: Option<u64>,
    tick_per_call_ns: Option<u64>,
}

#[derive(Deserialize)]
struct MountCase {
    guest_path: String,
    #[serde(default)]
    writable: bool,
    #[serde(default)]
    files: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct DoorCase {
    enabled: bool,
    mode: String,
}

/// Staged in-memory virtual mount matching Python/Node PathMountAdapter commit-on-clean-close
/// and rollback-on-trap semantics.
struct StagedMount {
    writable: bool,
    files: BTreeMap<String, Vec<u8>>,
    next_handle: u64,
    handles: BTreeMap<u64, StagedHandle>,
}

struct StagedHandle {
    path: String,
    is_dir: bool,
    writable: bool,
    buf: Vec<u8>,
    dirty: bool,
}

impl StagedMount {
    fn new(writable: bool, files: BTreeMap<String, Vec<u8>>) -> Self {
        Self {
            writable,
            files,
            next_handle: 1,
            handles: BTreeMap::new(),
        }
    }

    fn stat_for(path: &str, size: u64, is_dir: bool) -> FileStat {
        FileStat {
            dev: 1,
            ino: (path
                .bytes()
                .fold(1u64, |a, b| a.wrapping_mul(31).wrapping_add(b as u64)))
                | 1,
            file_type: if is_dir {
                FileType::Directory
            } else {
                FileType::RegularFile
            },
            nlink: 1,
            size,
            atim_ns: 0,
            mtim_ns: 0,
            ctim_ns: 0,
        }
    }

    fn dispatch(&mut self, req: FsRequest) -> Result<FsReply, FsError> {
        match req {
            FsRequest::StatPath { path, .. } => {
                let norm = path.trim_start_matches('/').to_string();
                if norm.is_empty() {
                    return Ok(FsReply::Stat(Self::stat_for("", 0, true)));
                }
                match self.files.get(&norm) {
                    Some(b) => Ok(FsReply::Stat(Self::stat_for(&norm, b.len() as u64, false))),
                    None => Err(FsError::errno(Errno::NoEnt)),
                }
            }
            FsRequest::Open {
                path,
                open_flags,
                access,
                ..
            } => {
                let norm = path.trim_start_matches('/').to_string();
                if norm.is_empty() {
                    let id = self.next_handle;
                    self.next_handle += 1;
                    self.handles.insert(
                        id,
                        StagedHandle {
                            path: norm.clone(),
                            is_dir: true,
                            writable: false,
                            buf: Vec::new(),
                            dirty: false,
                        },
                    );
                    return Ok(FsReply::Opened(wasiverse_wasi_p1::OpenedHandle {
                        handle: id,
                        stat: Self::stat_for("", 0, true),
                    }));
                }
                let want_write = access != wasiverse_wasi_p1::AccessMode::ReadOnly
                    || open_flags.create
                    || open_flags.truncate;
                if want_write && !self.writable {
                    return Err(FsError::errno(Errno::Rofs));
                }
                let existing = self.files.get(&norm).cloned();
                let (buf, dirty) = match existing {
                    Some(_) if open_flags.create && open_flags.exclusive => {
                        return Err(FsError::errno(Errno::Exist));
                    }
                    Some(_) if open_flags.truncate => (Vec::new(), true),
                    Some(b) => (b, false),
                    None if open_flags.create => (Vec::new(), true),
                    None => return Err(FsError::errno(Errno::NoEnt)),
                };
                let size = buf.len() as u64;
                let id = self.next_handle;
                self.next_handle += 1;
                self.handles.insert(
                    id,
                    StagedHandle {
                        path: norm.clone(),
                        is_dir: false,
                        writable: want_write,
                        buf,
                        dirty,
                    },
                );
                Ok(FsReply::Opened(wasiverse_wasi_p1::OpenedHandle {
                    handle: id,
                    stat: Self::stat_for(&norm, size, false),
                }))
            }
            FsRequest::ReadAt {
                handle,
                offset,
                max_bytes,
                ..
            } => {
                let h = self.handles.get(&handle).ok_or(Errno::Badf)?;
                if h.is_dir {
                    return Err(FsError::errno(Errno::IsDir));
                }
                let start = (offset as usize).min(h.buf.len());
                let end = start.saturating_add(max_bytes).min(h.buf.len());
                Ok(FsReply::Bytes(h.buf[start..end].to_vec()))
            }
            FsRequest::Write {
                handle,
                target,
                data,
                ..
            } => {
                let h = self.handles.get_mut(&handle).ok_or(Errno::Badf)?;
                if !self.writable || !h.writable {
                    return Err(FsError::errno(Errno::Perm));
                }
                let off = match target {
                    WriteTarget::Append => h.buf.len(),
                    WriteTarget::At(o) => o as usize,
                };
                let need = off.saturating_add(data.len());
                if need > h.buf.len() {
                    h.buf.resize(need, 0);
                }
                h.buf[off..off + data.len()].copy_from_slice(&data);
                h.dirty = true;
                Ok(FsReply::Written(data.len() as u64))
            }
            FsRequest::Close { handle, commit, .. } => {
                if let Some(h) = self.handles.remove(&handle)
                    && commit
                    && h.dirty
                    && !h.is_dir
                    && self.writable
                {
                    self.files.insert(h.path, h.buf);
                }
                Ok(FsReply::Unit)
            }
            _ => Err(FsError::errno(Errno::NoSys)),
        }
    }
}

fn b64_encode(input: &[u8]) -> String {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(T[((triple >> 18) & 0x3f) as usize] as char);
        out.push(T[((triple >> 12) & 0x3f) as usize] as char);
        out.push(if chunk.len() > 1 {
            T[((triple >> 6) & 0x3f) as usize] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            T[(triple & 0x3f) as usize] as char
        } else {
            '='
        });
    }
    out
}

fn b64_decode(s: &str) -> Vec<u8> {
    let bytes: Vec<u8> = s.bytes().filter(|b| !b.is_ascii_whitespace()).collect();
    let val = |b: u8| -> u8 {
        match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => 0,
        }
    };
    let mut out = Vec::new();
    for chunk in bytes.as_chunks::<4>().0 {
        let v0 = val(chunk[0]) as u32;
        let v1 = val(chunk[1]) as u32;
        let p2 = chunk[2] == b'=';
        let p3 = chunk[3] == b'=';
        let v2 = if p2 { 0 } else { val(chunk[2]) as u32 };
        let v3 = if p3 { 0 } else { val(chunk[3]) as u32 };
        let triple = (v0 << 18) | (v1 << 12) | (v2 << 6) | v3;
        out.push(((triple >> 16) & 0xff) as u8);
        if !p2 {
            out.push(((triple >> 8) & 0xff) as u8);
        }
        if !p3 {
            out.push((triple & 0xff) as u8);
        }
    }
    out
}

fn parse_seed(hex: &str) -> [u8; 32] {
    let b = hex.as_bytes();
    let nib = |c: u8| match c {
        b'0'..=b'9' => c - b'0',
        b'a'..=b'f' => c - b'a' + 10,
        b'A'..=b'F' => c - b'A' + 10,
        _ => panic!("bad hex"),
    };
    let mut out = [0u8; 32];
    for i in 0..32 {
        out[i] = (nib(b[i * 2]) << 4) | nib(b[i * 2 + 1]);
    }
    out
}

fn compile_wat_dir(src_dir: &Path, out_dir: &Path) {
    fs::create_dir_all(out_dir).expect("create wasm out dir");
    for entry in fs::read_dir(src_dir).expect("read fixtures dir").flatten() {
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("wat") {
            continue;
        }
        let wasm = wat::parse_file(&path).expect("compile wat fixture");
        let stem = path.file_stem().unwrap().to_string_lossy();
        fs::write(out_dir.join(format!("{stem}.wasm")), wasm).expect("write compiled wasm");
    }
}

/// A writable mount's files, shared by the run that serves it and the driver that reads it after.
type SharedStaged = Arc<Mutex<StagedMount>>;

/// A writable mount the caller serves, shared with the driver so it can read the files after.
struct SharedMount(SharedStaged);

impl HandleFileProvider for SharedMount {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        self.0
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .dispatch(request)
    }
}

fn determinism(det: &DetSpec) -> Determinism {
    if let Some(seed) = &det.preset {
        return Determinism::deterministic(parse_seed(seed));
    }
    let virtual_clock = det.virtual_clock;
    {
        let mut o = Determinism::default();
        o.seed = det.seed_hex.as_deref().map(parse_seed);
        o.realtime_start_ns =
            virtual_clock.then(|| det.realtime_start_ns.unwrap_or(1_767_225_600_000_000_000));
        o.monotonic_start_ns = virtual_clock.then(|| det.monotonic_start_ns.unwrap_or(0));
        o.tick_per_call_ns = det.tick_per_call_ns.unwrap_or(1_000);
        o.advance_on_poll_sleep = true;
        o
    }
}

/// The run's options for `case`, the writable mount it serves, and the streamed output it collects.
fn run_options(case: &Case) -> (RunOptions, Option<SharedStaged>, Arc<Mutex<Vec<u8>>>) {
    let defaults = RunOptions::default();
    let mut opts = RunOptions::default();
    opts.env = case.env.clone();
    opts.stdin = case
        .stdin_b64
        .as_deref()
        .map(b64_decode)
        .unwrap_or_default();
    opts.max_fuel = case.max_fuel;
    opts.max_memory_bytes = case.max_memory_bytes.or(defaults.max_memory_bytes);
    opts.max_output_bytes = case.max_output_bytes.or(defaults.max_output_bytes);
    opts.output_keep = match case.output_keep.as_deref() {
        Some("tail") => OutputKeep::Tail,
        _ => OutputKeep::Head,
    };
    opts.max_file_calls = case.max_file_calls;
    opts.max_host_call_bytes = case.max_host_call_bytes.or(defaults.max_host_call_bytes);
    opts.cwd = case.cwd.clone();
    opts.determinism = case
        .determinism
        .as_ref()
        .map(determinism)
        .unwrap_or_default();
    if let Some(door) = case.host_door.as_ref().filter(|d| d.enabled) {
        let pong = door.mode == "prefix_pong";
        opts.on_host_call = Some(OnHostCall::new(move |frame| {
            pong.then(|| [b"pong:".as_slice(), frame].concat())
        }));
    }
    if case.tools {
        opts.tools = named_tools();
        opts.gate = case.gate.as_ref().map(named_gate);
        opts.max_tool_requests = case.max_tool_requests.or(defaults_tool_calls());
        opts.max_tool_request_bytes = case
            .max_tool_request_bytes
            .or(RunOptions::default().max_tool_request_bytes);
    }
    if case.pre_cancel {
        let cancel = CancelHandle::new();
        cancel.cancel();
        opts.cancel = Some(cancel);
    }
    let streamed: Arc<Mutex<Vec<u8>>> = Arc::default();
    if case.stream_output {
        let sink = Arc::clone(&streamed);
        opts.on_output = Some(OnOutput::new(move |chunk| {
            sink.lock()
                .unwrap_or_else(|e| e.into_inner())
                .extend_from_slice(&chunk.data);
        }));
    }
    let mut writable = None;
    for m in &case.mounts {
        let mut files = BTreeMap::new();
        for (rel, b64) in &m.files {
            files.insert(rel.trim_start_matches('/').to_string(), b64_decode(b64));
        }
        let source = if m.writable {
            let staged = Arc::new(Mutex::new(StagedMount::new(true, files)));
            writable.get_or_insert_with(|| Arc::clone(&staged));
            MountSource::Provider(Arc::new(SharedMount(staged)))
        } else {
            MountSource::Memory(files)
        };
        opts.mounts.push(if m.writable {
            Mount::writable(source, m.guest_path.clone())
        } else {
            Mount::read_only(source, m.guest_path.clone())
        });
    }
    (opts, writable, streamed)
}

fn snapshot_dir_b64(dir: &Path) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    if let Ok(rd) = fs::read_dir(dir) {
        for entry in rd.flatten() {
            let p = entry.path();
            if p.is_file() {
                let name = entry.file_name().to_string_lossy().to_string();
                let bytes = fs::read(&p).unwrap_or_default();
                out.insert(name, b64_encode(&bytes));
            }
        }
    }
    out
}

/// The row of a case the host refused before the guest started.
fn refused_row(id: &str) -> Value {
    json!({
        "id": id,
        "exit_code": null,
        "stopped": null,
        "stdout_b64": "",
        "stderr_b64": "",
        "fuel_used": null,
        "output_truncated": false,
        "fs_after": {},
        "refused": true,
    })
}

fn run_case(wv: &Wasiverse, wasm_dir: &Path, case: &Case) -> Value {
    let stem = Path::new(&case.fixture)
        .file_stem()
        .unwrap()
        .to_string_lossy();
    let wasm = fs::read(wasm_dir.join(format!("{stem}.wasm"))).expect("read compiled wasm");
    let (mut opts, writable, streamed) = run_options(case);
    let mut grant_dirs: Vec<PathBuf> = Vec::new();
    for (idx, g) in case.grants.iter().enumerate() {
        let dir = wasm_dir.join(format!("grant-{}-{idx}", case.id));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create grant dir");
        for (rel, b64) in &g.files {
            fs::write(dir.join(rel), b64_decode(b64)).expect("seed grant file");
        }
        let mut grant = Grant::read_only(dir.clone(), g.guest_path.clone());
        grant.writable = g.writable;
        opts.grants.push(grant);
        grant_dirs.push(dir);
    }
    let default_args = [case.id.clone()];
    let args = if case.args.is_empty() {
        &default_args[..]
    } else {
        &case.args[..]
    };
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let out = match wv.run_wasm(&wasm, &args, opts) {
        Ok(out) => out,
        Err(Error::Invalid { .. } | Error::InvalidGrant { .. }) => return refused_row(&case.id),
        Err(e) => panic!("run {}: {e}", case.id),
    };
    let fs_after: BTreeMap<String, String> = if let Some(first_dir) = grant_dirs.first() {
        snapshot_dir_b64(first_dir)
    } else if let Some(m) = writable {
        let m = m.lock().unwrap_or_else(|e| e.into_inner());
        m.files
            .iter()
            .map(|(k, v)| (k.clone(), b64_encode(v)))
            .collect()
    } else {
        BTreeMap::new()
    };
    let mut row = json!({
        "id": case.id,
        "exit_code": out.exit_code,
        "stopped": out.stopped.as_ref().map(wasiverse::StopReason::as_str),
        "stdout_b64": b64_encode(&out.stdout),
        "stderr_b64": b64_encode(&out.stderr),
        "fuel_used": out.fuel_used,
        "output_truncated": !out.truncated.is_empty(),
        "fs_after": fs_after,
    });
    if case.stream_output {
        let streamed = streamed.lock().unwrap_or_else(|e| e.into_inner());
        row["streamed_b64"] = json!(b64_encode(&streamed));
    }
    if case.tools {
        row["tools_record"] = out.tools.as_ref().map_or(Value::Null, record_row);
    }
    row
}

fn defaults_tool_calls() -> Option<u64> {
    RunOptions::default().max_tool_requests
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mut compile_src: Option<PathBuf> = None;
    let mut wasm_dir: Option<PathBuf> = None;
    let mut cases_path: Option<PathBuf> = None;
    let mut idx = 1;
    while idx < args.len() {
        match args[idx].as_str() {
            "--compile-dir" => {
                idx += 1;
                compile_src = Some(PathBuf::from(&args[idx]));
            }
            "--wasm-dir" => {
                idx += 1;
                wasm_dir = Some(PathBuf::from(&args[idx]));
            }
            "--cases" => {
                idx += 1;
                cases_path = Some(PathBuf::from(&args[idx]));
            }
            other => panic!("unknown arg: {other}"),
        }
        idx += 1;
    }
    let out_dir = wasm_dir.expect("--wasm-dir is required");
    if let Some(src) = compile_src {
        compile_wat_dir(&src, &out_dir);
    }
    if let Some(cp) = cases_path {
        let suite: Suite = serde_json::from_str(&fs::read_to_string(&cp).expect("read cases.json"))
            .expect("parse cases.json");
        let wv = Wasiverse::with_options({
            let mut o = WasiverseOptions::default();
            o.store = Some(out_dir.join("store"));
            o.cache = Cache::Off;
            o
        })
        .expect("a front door");
        let results: Vec<Value> = suite
            .cases
            .iter()
            .map(|c| run_case(&wv, &out_dir, c))
            .collect();
        println!("{}", serde_json::to_string_pretty(&results).unwrap());
    }
}
