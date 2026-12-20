#![forbid(unsafe_code)]
//! `wasiverse run`: run a catalog program, fetching it first when it is not downloaded, or a
//! `.wasm` module given by path. Every word after the program goes to the program.

use crate::args::{
    format_bytes, load_manifest, next_val, resolve_cache_config, resolve_store_dir,
    validate_cpu_profile,
};
use crate::download::fetch_program;
use crate::output::{self, errln};
use serde_json::json;
use std::io::{IsTerminal, Read};
use std::path::{Path, PathBuf};
use std::time::Duration;
use wasiverse::internal::{self, ArtifactStore, PoolConfig};
use wasiverse::{
    Completed, Determinism, DownloadedFile, Entrypoint, Error, Grant, Root, RunOptions, Wasiverse,
};
use wasiverse_core::config::{Defaults, HostGrant};
use wasiverse_core::process::process;
use wasiverse_core::wasm_limits::{WasmLimits, check_wasm_limits};

const DEFAULT_MAX_STDIN_BYTES: usize = 64 * 1024 * 1024;

/// The environment variable that turns off the first run's download, as `--no-download` does.
const NO_DOWNLOAD_ENV: &str = "WASIVERSE_NO_DOWNLOAD";

const USAGE: &str = "Usage: wasiverse run [options] <program> [args...]
       wasiverse run [options] --wasm <path> [args...]

Runs a catalog program (a name or an alias); a program not downloaded yet is fetched and
verified first, unless --no-download or WASIVERSE_NO_DOWNLOAD=1 is given. Every word after the
program goes to the program. Standard input is read whole when it is a pipe or a file.

Options:
    --wasm <path>              Run a WebAssembly file instead of a catalog program
    --no-download              Do not fetch a program that is not downloaded
    --grant <host:sandbox>     Give the program a host folder, read-only
    --grant-writable <host:sandbox>  Give the program a host folder it may write
    --root <folder>            Give the program a host folder as /, writable
    --cwd <sandbox_path>       Start the program in this folder
    --env <KEY=VALUE>          Give the program this variable; repeat for more. The program
                               sees only the variables named here, none of the command's own
    --entrypoint <name>        With --wasm, start at this export, or 'command' or 'reactor'
    --max-memory-bytes <N>     Memory limit, bytes
    --timeout-s <F>            Time limit, seconds
    --max-fuel <N>             Fuel limit, in WebAssembly instructions
    --max-output-bytes <N>     Output limit, bytes
    --max-stdin-bytes <N>      Standard input limit, bytes
    --max-file-calls <N>       File-call limit
    --max-open-files <N>       Open-file limit
    --max-wasm-bytes <N|none>  With --wasm, the largest file compiled, bytes
    --max-wasm-function-cost <N|none>  With --wasm, the highest estimated compile cost
                               of one function
    --seed <hex64>             Seed the program's random numbers
    --virtual-clock            Give the program a clock that only it moves
    --store <path>             The program store ($WASIVERSE_STORE)
    --cache-dir <path>         The compile cache ($WASIVERSE_CACHE)
    --system-cache             Use the system-wide compile cache
    --trust-copied-cache       Load compiled programs from a cache copied from another folder
                               or host. A compiled program is native code: copy only a cache
                               you made, from a place only you can write
    --cpu-profile <profile>    portable or native
    --catalog <path>           A catalog file other than the built-in one
    --json                     Print one JSON object with the outputs and counters";

struct RunOpts {
    program: Option<String>,
    wasm: Option<PathBuf>,
    manifest: Option<PathBuf>,
    dir: Option<PathBuf>,
    cache_dir: Option<PathBuf>,
    system_cache: bool,
    trust_copied_cache: bool,
    cpu_profile: String,
    max_memory_bytes: Option<usize>,
    deadline: Option<Duration>,
    max_fuel: Option<u64>,
    max_output_bytes: Option<usize>,
    max_stdin_bytes: usize,
    max_file_calls: Option<u64>,
    max_open_files: Option<usize>,
    max_wasm_bytes: Option<usize>,
    max_wasm_function_cost: Option<u64>,
    grants: Vec<HostGrant>,
    root: Option<PathBuf>,
    cwd: Option<String>,
    env: std::collections::BTreeMap<String, String>,
    entrypoint: Option<String>,
    seed: Option<[u8; 32]>,
    virtual_clock: bool,
    json: bool,
    help: bool,
    no_download: bool,
    guest_args: Vec<String>,
}

fn default_run_opts() -> RunOpts {
    let d = Defaults::default();
    RunOpts {
        program: None,
        wasm: None,
        manifest: None,
        dir: None,
        cache_dir: None,
        system_cache: false,
        trust_copied_cache: false,
        cpu_profile: "portable".to_string(),
        max_memory_bytes: d.max_memory_bytes,
        deadline: d.timeout_s.map(Duration::from_secs_f64),
        max_fuel: d.max_fuel,
        max_output_bytes: d.max_output_bytes,
        max_stdin_bytes: DEFAULT_MAX_STDIN_BYTES,
        max_file_calls: d.max_file_calls,
        max_open_files: d.max_open_files,
        max_wasm_bytes: RunOptions::default().max_wasm_bytes,
        max_wasm_function_cost: RunOptions::default().max_wasm_function_cost,
        grants: Vec::new(),
        root: None,
        cwd: None,
        env: std::collections::BTreeMap::new(),
        entrypoint: None,
        seed: None,
        virtual_clock: false,
        json: false,
        help: false,
        no_download: false,
        guest_args: Vec::new(),
    }
}

fn parse_grant_spec(spec: &str, writable: bool) -> Result<HostGrant, String> {
    let Some((host, guest)) = spec.rsplit_once(':') else {
        return Err(format!(
            "invalid grant '{spec}' (expected '<host_dir>:<sandbox_path>')"
        ));
    };
    if host.is_empty() || !guest.starts_with('/') {
        return Err(format!(
            "invalid grant '{spec}' (the host path must be non-empty and the sandbox path must start with '/')"
        ));
    }
    Ok(HostGrant {
        host_path: PathBuf::from(host),
        guest_path: guest.to_string(),
        writable,
    })
}

fn parse_hex_seed(hex: &str) -> Result<[u8; 32], String> {
    if hex.len() != 64 {
        return Err("--seed must be exactly 64 hexadecimal characters (32 bytes)".to_string());
    }
    let mut out = [0u8; 32];
    let bytes = hex.as_bytes();
    for i in 0..32 {
        let hi = hex_nibble(bytes[i * 2])?;
        let lo = hex_nibble(bytes[i * 2 + 1])?;
        out[i] = (hi << 4) | lo;
    }
    Ok(out)
}

fn hex_nibble(b: u8) -> Result<u8, String> {
    match b {
        b'0'..=b'9' => Ok(b - b'0'),
        b'a'..=b'f' => Ok(b - b'a' + 10),
        b'A'..=b'F' => Ok(b - b'A' + 10),
        _ => Err("--seed contains non-hexadecimal character".to_string()),
    }
}

/// A compile limit's refusal as the command spells the limit, by its flag. The engine's words
/// name the limit as the libraries do, and hold none of the caller's text.
pub(crate) fn in_flag_words(refusal: &str) -> String {
    refusal
        .replace(
            "over max_wasm_function_cost (",
            "over --max-wasm-function-cost (",
        )
        .replace("over max_wasm_bytes (", "over --max-wasm-bytes (")
}

/// A compile limit's value: a positive integer, or `none` for no limit.
pub(crate) fn compile_limit(
    args: &[String],
    idx: &mut usize,
    name: &str,
) -> Result<Option<u64>, String> {
    let value = next_val(args, idx, name)?;
    if value == "none" {
        return Ok(None);
    }
    match value.parse::<u64>() {
        Ok(n) if n > 0 => Ok(Some(n)),
        _ => Err(format!("{name} must be a positive integer or none")),
    }
}

fn apply_limit_flag(
    flag: &str,
    args: &[String],
    idx: &mut usize,
    opts: &mut RunOpts,
) -> Result<bool, String> {
    match flag {
        "--max-memory-bytes" => {
            let bytes: u64 = next_val(args, idx, "--max-memory-bytes")?
                .parse()
                .map_err(|_| "--max-memory-bytes must be a positive integer")?;
            if bytes == 0 || bytes > 4 << 30 {
                return Err(
                    "--max-memory-bytes must be between 1 and 4294967296 (4 GiB)".to_string(),
                );
            }
            opts.max_memory_bytes = Some(
                usize::try_from(bytes)
                    .map_err(|_| "--max-memory-bytes is past what this machine can address")?,
            );
        }
        "--timeout-s" => {
            let secs: f64 = next_val(args, idx, "--timeout-s")?
                .parse()
                .map_err(|_| "--timeout-s must be a positive number")?;
            if !secs.is_finite() || secs <= 0.0 {
                return Err("--timeout-s must be finite and positive".to_string());
            }
            // A number past what a duration holds is refused, not turned into a crash, and one
            // that rounds to no time at all is refused here rather than by the library.
            let deadline = Duration::try_from_secs_f64(secs)
                .map_err(|_| "--timeout-s is too long to hold".to_string())?;
            if deadline.is_zero() {
                return Err("--timeout-s is shorter than a nanosecond".to_string());
            }
            opts.deadline = Some(deadline);
        }
        "--max-fuel" => {
            let fuel: u64 = next_val(args, idx, "--max-fuel")?
                .parse()
                .map_err(|_| "--max-fuel must be a non-negative integer")?;
            opts.max_fuel = Some(fuel);
        }
        "--max-output-bytes" => {
            let n: usize = next_val(args, idx, "--max-output-bytes")?
                .parse()
                .map_err(|_| "--max-output-bytes must be a non-negative integer")?;
            opts.max_output_bytes = Some(n);
        }
        "--max-stdin-bytes" => {
            let n: usize = next_val(args, idx, "--max-stdin-bytes")?
                .parse()
                .map_err(|_| "--max-stdin-bytes must be a non-negative integer")?;
            opts.max_stdin_bytes = n;
        }
        "--max-file-calls" => {
            let n: u64 = next_val(args, idx, "--max-file-calls")?
                .parse()
                .map_err(|_| "--max-file-calls must be a non-negative integer")?;
            opts.max_file_calls = Some(n);
        }
        "--max-open-files" => {
            let n: usize = next_val(args, idx, "--max-open-files")?
                .parse()
                .map_err(|_| "--max-open-files must be a positive integer")?;
            if n == 0 {
                return Err("--max-open-files must be positive".to_string());
            }
            opts.max_open_files = Some(n);
        }
        "--max-wasm-bytes" => {
            opts.max_wasm_bytes = compile_limit(args, idx, "--max-wasm-bytes")?
                .map(usize::try_from)
                .transpose()
                .map_err(|_| "--max-wasm-bytes is too large")?;
        }
        "--max-wasm-function-cost" => {
            opts.max_wasm_function_cost = compile_limit(args, idx, "--max-wasm-function-cost")?;
        }
        _ => return Ok(false),
    }
    Ok(true)
}

fn parse_run_args(args: &[String]) -> Result<RunOpts, String> {
    let mut opts = default_run_opts();
    let mut idx = 0;
    while idx < args.len() {
        let arg = args[idx].as_str();
        if arg == "--" {
            opts.guest_args.extend_from_slice(&args[idx + 1..]);
            break;
        }
        if apply_limit_flag(arg, args, &mut idx, &mut opts)? {
            idx += 1;
            continue;
        }
        match arg {
            "-h" | "--help" => opts.help = true,
            "--system-cache" => opts.system_cache = true,
            "--trust-copied-cache" => opts.trust_copied_cache = true,
            "--virtual-clock" => opts.virtual_clock = true,
            "--json" => opts.json = true,
            "--no-download" => opts.no_download = true,
            "--program" => opts.program = Some(next_val(args, &mut idx, "--program")?),
            "--wasm" => opts.wasm = Some(PathBuf::from(next_val(args, &mut idx, "--wasm")?)),
            "--catalog" => {
                opts.manifest = Some(PathBuf::from(next_val(args, &mut idx, "--catalog")?))
            }
            "--store" => opts.dir = Some(PathBuf::from(next_val(args, &mut idx, "--store")?)),
            "--cache-dir" => {
                opts.cache_dir = Some(PathBuf::from(next_val(args, &mut idx, "--cache-dir")?))
            }
            "--cpu-profile" => {
                opts.cpu_profile =
                    validate_cpu_profile(&next_val(args, &mut idx, "--cpu-profile")?)?
            }
            "--grant" => {
                let g = parse_grant_spec(&next_val(args, &mut idx, "--grant")?, false)?;
                opts.grants.push(g);
            }
            "--grant-writable" => {
                let g = parse_grant_spec(&next_val(args, &mut idx, "--grant-writable")?, true)?;
                opts.grants.push(g);
            }
            "--root" => opts.root = Some(PathBuf::from(next_val(args, &mut idx, "--root")?)),
            "--cwd" => opts.cwd = Some(next_val(args, &mut idx, "--cwd")?),
            "--env" => {
                let spec = next_val(args, &mut idx, "--env")?;
                let Some((key, value)) = spec.split_once('=').filter(|(k, _)| !k.is_empty()) else {
                    return Err(format!("invalid --env '{spec}' (expected 'KEY=VALUE')"));
                };
                opts.env.insert(key.to_string(), value.to_string());
            }
            "--entrypoint" => opts.entrypoint = Some(next_val(args, &mut idx, "--entrypoint")?),
            "--seed" => opts.seed = Some(parse_hex_seed(&next_val(args, &mut idx, "--seed")?)?),
            other if other.starts_with('-') && other != "-" => {
                return Err(format!("unknown option '{other}' for run"));
            }
            word => {
                // The first word that is not an option names the program, unless --wasm or
                // --program already did; it and every word after it go to the program otherwise.
                if opts.program.is_none() && opts.wasm.is_none() {
                    opts.program = Some(word.to_string());
                    opts.guest_args.extend_from_slice(&args[idx + 1..]);
                } else {
                    opts.guest_args.extend_from_slice(&args[idx..]);
                }
                break;
            }
        }
        idx += 1;
    }
    Ok(opts)
}

pub fn cmd_run(args: &[String]) -> u8 {
    let opts = match parse_run_args(args) {
        Ok(o) => o,
        Err(e) => {
            errln!("error: {e}\n{USAGE}");
            return 2;
        }
    };
    if opts.help {
        return output::out_line(USAGE).err().unwrap_or(0);
    }
    if opts.program.is_some() == opts.wasm.is_some() {
        errln!("error: name one program, or one WebAssembly file with --wasm <path>\n{USAGE}");
        return 2;
    }
    let wv = match front_door(&opts) {
        Ok(w) => w,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    if let Some(wasm_path) = opts.wasm.as_deref() {
        run_arbitrary_wasm(&wv, &opts, wasm_path)
    } else {
        run_catalog_program(&wv, &opts, opts.program.as_deref().unwrap())
    }
}

/// Wasiverse a run goes through: the store at `--store` with the catalog `--catalog`
/// names, and the compile cache and CPU profile the options give. A catalog of the caller's
/// own never installs compiled modules on a run's first download.
fn front_door(opts: &RunOpts) -> Result<Wasiverse, String> {
    let (manifest, _) = load_manifest(opts.manifest.as_deref())?;
    let store_dir = resolve_store_dir(opts.dir.as_deref())?;
    let mut cache_cfg = resolve_cache_config(opts.cache_dir.as_deref(), opts.system_cache)?;
    cache_cfg.trust_copied_cache = opts.trust_copied_cache;
    let mut pool_cfg = PoolConfig::on_demand();
    pool_cfg.cpu_profile = opts.cpu_profile.clone();
    let store = ArtifactStore::new(store_dir, manifest);
    let wv = internal::from_parts(store, pool_cfg, cache_cfg)
        .map_err(|e| format!("engine init failed: {e}"))?;
    Ok(wv)
}

fn read_bounded_stdin(max_bytes: usize) -> Result<Vec<u8>, String> {
    if std::io::stdin().is_terminal() {
        return Ok(Vec::new());
    }
    let mut buf = Vec::new();
    let limit = (max_bytes as u64).saturating_add(1);
    std::io::stdin()
        .take(limit)
        .read_to_end(&mut buf)
        .map_err(|e| format!("failed reading stdin: {e}"))?;
    if buf.len() > max_bytes {
        return Err(format!(
            "stdin exceeds --max-stdin-bytes limit ({max_bytes} bytes)"
        ));
    }
    Ok(buf)
}

/// The run's options from the command's, with its standard input: no host import, no tools, and
/// output taken whole.
fn run_options(opts: &RunOpts, stdin: Vec<u8>) -> RunOptions {
    // The library's preset, with the random source and the clocks only as the flags ask.
    let mut determinism = Determinism::default();
    if opts.seed.is_some() || opts.virtual_clock {
        let preset = Determinism::deterministic([0; 32]);
        determinism = {
            let mut o = preset.clone();
            o.seed = opts.seed;
            o
        };
        if !opts.virtual_clock {
            let d = Determinism::default();
            determinism.realtime_start_ns = d.realtime_start_ns;
            determinism.monotonic_start_ns = d.monotonic_start_ns;
            determinism.tick_per_call_ns = d.tick_per_call_ns;
            determinism.advance_on_poll_sleep = d.advance_on_poll_sleep;
        }
    }
    {
        let mut o = RunOptions::default();
        o.stdin = stdin;
        o.grants = opts
            .grants
            .iter()
            .map(|g| {
                let mut grant = Grant::read_only(g.host_path.clone(), g.guest_path.clone());
                grant.writable = g.writable;
                grant
            })
            .collect();
        o.root = opts.root.clone().map(Root::Folder);
        o.cwd = opts.cwd.clone();
        o.env = opts.env.clone();
        o.entrypoint = match opts.entrypoint.as_deref() {
            None | Some("command") => Entrypoint::Command,
            Some("reactor") => Entrypoint::Reactor,
            Some(name) => Entrypoint::Export(name.to_string()),
        };
        o.max_memory_bytes = opts.max_memory_bytes;
        o.timeout = opts.deadline;
        o.max_fuel = opts.max_fuel;
        o.max_output_bytes = opts.max_output_bytes;
        o.max_file_calls = opts.max_file_calls;
        o.max_open_files = opts.max_open_files;
        o.max_wasm_bytes = opts.max_wasm_bytes;
        o.max_wasm_function_cost = opts.max_wasm_function_cost;
        o.determinism = determinism;
        o
    }
}

fn run_arbitrary_wasm(wv: &Wasiverse, opts: &RunOpts, wasm_path: &Path) -> u8 {
    let wasm_bytes = match std::fs::read(wasm_path) {
        Ok(b) => b,
        Err(e) => {
            errln!("error: cannot read '{}': {e}", wasm_path.display());
            return 1;
        }
    };
    // A file over a compile limit is refused before the input is read, so a caller whose input
    // never ends is not left waiting. A command starts with nothing compiled, so every file
    // would be checked before its compile anyway.
    let limits = WasmLimits {
        max_bytes: opts.max_wasm_bytes,
        max_function_cost: opts.max_wasm_function_cost,
    };
    if let Err(e) = check_wasm_limits(&wasm_bytes, &limits) {
        errln!("error: {}", in_flag_words(&e));
        return 1;
    }
    let stdin = match read_bounded_stdin(opts.max_stdin_bytes) {
        Ok(s) => s,
        Err(e) => {
            errln!("error: {e}");
            return 2;
        }
    };
    let label = wasm_path.display().to_string();
    let args: Vec<&str> = std::iter::once(label.as_str())
        .chain(opts.guest_args.iter().map(String::as_str))
        .collect();
    match wv.run_wasm(&wasm_bytes, &args, run_options(opts, stdin)) {
        Ok(done) => emit_run_output(opts, &label, done),
        Err(e) => {
            errln!("error: {e}");
            1
        }
    }
}

fn run_catalog_program(wv: &Wasiverse, opts: &RunOpts, program_name: &str) -> u8 {
    let store = internal::store(wv);
    let Some(entry) = store.manifest().resolve_program(program_name).cloned() else {
        errln!("error: unknown catalog program '{program_name}'");
        return 2;
    };
    let installed = wv
        .catalog()
        .into_iter()
        .any(|p| p.name == entry.name && p.downloaded);
    if !installed && let Err(reason) = first_run_download(wv, opts, &entry.name) {
        errln!(
            "error: {name} is not downloaded and could not be fetched ({reason}); \
             run 'wasiverse download {name}', or \
             'wasiverse download --from <folder> {name}' without a network",
            name = entry.name
        );
        return 3;
    }
    let stdin = match read_bounded_stdin(opts.max_stdin_bytes) {
        Ok(s) => s,
        Err(e) => {
            errln!("error: {e}");
            return 2;
        }
    };
    let args: Vec<&str> = opts.guest_args.iter().map(String::as_str).collect();
    let run = match wv.start(program_name, &args, run_options(opts, stdin)) {
        Ok(r) => r,
        Err(e) => return report_prepare_error(&e),
    };
    match run.finish() {
        Ok(done) => emit_run_output(opts, &entry.name, done),
        Err(e) => {
            errln!("error: {e}");
            1
        }
    }
}

/// Say why a program could not be prepared, in the library's words, and return its status: 3 when
/// the store holds no copy it can run, 2 for a name the catalog lacks, 1 otherwise.
fn report_prepare_error(e: &Error) -> u8 {
    errln!("error: {e}");
    match e.code() {
        "NOT_DOWNLOADED" => 3,
        "UNKNOWN_PROGRAM" => 2,
        _ => 1,
    }
}

/// Fetch a program a run needs, saying so on standard error first; the reason it could not be
/// fetched otherwise. `--no-download` and `$WASIVERSE_NO_DOWNLOAD=1` forbid it. Wasiverse
/// decides whether the download may install compiled modules, as its own download does.
fn first_run_download(
    wv: &Wasiverse,
    opts: &RunOpts,
    name: &str,
) -> Result<Vec<DownloadedFile>, String> {
    let env_off = std::env::var(NO_DOWNLOAD_ENV).is_ok_and(|v| !v.is_empty() && v != "0");
    if opts.no_download || env_off {
        return Err("downloads are turned off".to_string());
    }
    let store = internal::store(wv);
    let (count, bytes) =
        internal::files_to_fetch(wv, name, &opts.cpu_profile).map_err(|e| e.to_string())?;
    let (base, _) = wasiverse_store::download::effective_base_url(None, &store.manifest().base_url);
    let host = wasiverse_store::download::url_host(&base);
    let files = if count == 1 { "file" } else { "files" };
    errln!(
        "wasiverse: {name} is not downloaded; fetching {count} {files}, {} from {host}",
        format_bytes(bytes)
    );
    let verified =
        fetch_program(wv, name, wasiverse::DownloadFrom::Release).map_err(|e| e.to_string())?;
    errln!("wasiverse: verified {name}");
    Ok(verified)
}

fn emit_run_output(opts: &RunOpts, label: &str, out: Completed) -> u8 {
    let exit_code = out.exit_code;
    let stopped = out.stopped.as_ref().map(wasiverse::StopReason::as_str);
    let cli_exit = exit_code.unwrap_or(125);
    if opts.json {
        let st = process().stats.snapshot();
        let payload = json!({
            "program": label,
            "exit_code": exit_code,
            "stopped": stopped,
            "stdout": String::from_utf8_lossy(&out.stdout),
            "stderr": String::from_utf8_lossy(&out.stderr),
            "fuel_used": out.fuel_used,
            "peak_memory_bytes": out.peak_memory_bytes,
            "stats": {
                "compiled": st.compiled,
                "loaded_from_cache": st.loaded,
                "written_to_cache": st.written,
                "snapshots_made": st.snapshots_made,
                "snapshot_starts": st.snapshot_starts,
                "sessions_open": st.sessions_open,
                "tool_threads_running": st.tool_threads_running,
                "tool_calls_left_running": st.tool_calls_left_running,
            }
        });
        let text = serde_json::to_string_pretty(&payload).unwrap_or_default();
        if let Err(code) = output::out_line(&text) {
            return code;
        }
    } else {
        // The program's output is the command's output: a write that fails ends the command with
        // its own status, never in silence.
        if let Err(code) = output::out(&out.stdout) {
            return code;
        }
        if let Err(code) = output::err(&out.stderr) {
            return code;
        }
        if let Some(reason) = stopped {
            errln!("wasiverse: the program was stopped ({reason})");
        }
    }
    cli_exit
}
