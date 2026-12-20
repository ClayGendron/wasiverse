#![forbid(unsafe_code)]
//! `wasiverse compile` subcommand compiling verified catalog modules or cross-compiling to `--out`.

use crate::args::{
    load_manifest, next_val, resolve_cache_config, resolve_store_dir, validate_cpu_profile,
};
use crate::output::{self, errln, outln};
use crate::run::{compile_limit, in_flag_words};
use serde_json::json;

const COMPILE_USAGE: &str = "Usage: wasiverse compile (--program <name> | --wasm <path>) [--store <path>] [--cache-dir <path>] [--system-cache] [--cpu-profile portable|native] [--target <triple>] [--out <path>] [--max-wasm-bytes <N|none>] [--max-wasm-function-cost <N|none>] [--catalog <path>] [--json]";
use std::path::{Path, PathBuf};
use wasiverse::internal::{ArtifactStore, PoolConfig};
use wasiverse_catalog::sha256_hex;
use wasiverse_core::platform::write_atomic_private_file;
use wasiverse_core::wasm_limits::{WasmLimits, check_wasm_limits};
use wasiverse_core::{SandboxEngine, host_target_triple};

struct CompileOpts {
    program: Option<String>,
    wasm: Option<PathBuf>,
    manifest: Option<PathBuf>,
    dir: Option<PathBuf>,
    cache_dir: Option<PathBuf>,
    system_cache: bool,
    cpu_profile: String,
    target: Option<String>,
    out: Option<PathBuf>,
    /// The limits a file of the caller's own is held to before it is compiled.
    limits: WasmLimits,
    json: bool,
    help: bool,
}

fn parse_compile_args(args: &[String]) -> Result<CompileOpts, String> {
    let mut opts = CompileOpts {
        program: None,
        wasm: None,
        manifest: None,
        dir: None,
        cache_dir: None,
        system_cache: false,
        cpu_profile: "portable".to_string(),
        target: None,
        out: None,
        limits: WasmLimits::default(),
        json: false,
        help: false,
    };
    let mut idx = 0;
    while idx < args.len() {
        match args[idx].as_str() {
            "-h" | "--help" => opts.help = true,
            "--system-cache" => opts.system_cache = true,
            "--json" => opts.json = true,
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
            "--target" => opts.target = Some(next_val(args, &mut idx, "--target")?),
            "--out" => opts.out = Some(PathBuf::from(next_val(args, &mut idx, "--out")?)),
            "--max-wasm-bytes" => {
                opts.limits.max_bytes = compile_limit(args, &mut idx, "--max-wasm-bytes")?
                    .map(usize::try_from)
                    .transpose()
                    .map_err(|_| "--max-wasm-bytes is too large")?;
            }
            "--max-wasm-function-cost" => {
                opts.limits.max_function_cost =
                    compile_limit(args, &mut idx, "--max-wasm-function-cost")?;
            }
            other => return Err(format!("unknown option '{other}' for compile")),
        }
        idx += 1;
    }
    Ok(opts)
}

pub fn cmd_compile(args: &[String]) -> u8 {
    let opts = match parse_compile_args(args) {
        Ok(o) => o,
        Err(e) => {
            errln!("error: {e}\n{COMPILE_USAGE}");
            return 2;
        }
    };
    if opts.help {
        return output::out_line(COMPILE_USAGE).err().unwrap_or(0);
    }
    if opts.program.is_some() == opts.wasm.is_some() {
        errln!("error: specify exactly one of --program <name> or --wasm <path>");
        return 2;
    }
    if let Some(wasm_path) = opts.wasm.as_deref() {
        let Some(out_path) = opts.out.as_deref() else {
            errln!(
                "error: --wasm requires explicit --out <path> (a WebAssembly file of your own is never written into the guarded cache)"
            );
            return 2;
        };
        return compile_to_out(&opts, wasm_path, out_path);
    }
    compile_catalog_program(&opts)
}

fn compile_catalog_program(opts: &CompileOpts) -> u8 {
    let program_name = opts.program.as_deref().unwrap();
    let (manifest, _) = match load_manifest(opts.manifest.as_deref()) {
        Ok(m) => m,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    let store_dir = match resolve_store_dir(opts.dir.as_deref()) {
        Ok(d) => d,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    let Some(entry) = manifest.resolve_program(program_name).cloned() else {
        errln!("error: unknown catalog program '{program_name}'");
        return 2;
    };
    let store = ArtifactStore::new(store_dir, manifest);
    let verified = match store.verify_program_readonly(&entry.name) {
        Ok(v) => v,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    let Some(guest) = entry.primary_guest_file().and_then(|p| {
        verified
            .iter()
            .find(|f| f.role == p.role && f.sha256 == p.sha256)
    }) else {
        errln!("error: program '{program_name}' has no staged wasm file");
        return 1;
    };
    if let Some(out_path) = opts.out.as_deref() {
        return compile_to_out(opts, &guest.path, out_path);
    }
    let cache_cfg = match resolve_cache_config(opts.cache_dir.as_deref(), opts.system_cache) {
        Ok(c) => c,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    let mut pool_cfg = PoolConfig::on_demand();
    pool_cfg.cpu_profile = opts.cpu_profile.clone();
    let engine = match SandboxEngine::new(pool_cfg, cache_cfg) {
        Ok(e) => e,
        Err(e) => {
            errln!("error: engine init failed: {e}");
            return 1;
        }
    };
    if let Err(e) = engine.load_or_compile_wasm_file(&guest.path, Some(&guest.sha256)) {
        errln!("error: compile failed: {e}");
        return 1;
    }
    let compat = engine.module_cache().engine_compat_hash();
    let written = if opts.json {
        outln!(
            "{}",
            serde_json::to_string_pretty(&json!({
                "program": program_name,
                "wasm_sha256": guest.sha256,
                "cpu_profile": opts.cpu_profile,
                "engine_compat_hash": compat,
                "cache_dir": engine.module_cache().cache_dir(),
            }))
            .unwrap_or_default()
        )
    } else {
        outln!("compiled {program_name} into cache (compat={compat})")
    };
    written.err().unwrap_or(0)
}

/// The compile cache that `out_path` would be written inside, if any. A compiled program is native
/// code that a run loads without a check of what it does, so a file of the caller's never enters
/// a cache folder this command knows: the platform's, `WASIVERSE_CACHE`, or `--cache-dir`. The
/// folders are compared by identity, so a link or another spelling of the way is no help.
fn cache_holding(opts: &CompileOpts, out_path: &Path) -> Result<Option<PathBuf>, String> {
    use wasiverse_core::platform::{all_computable_cache_dirs, walk_host_path};
    let parent = match out_path.parent() {
        Some(p) if !p.as_os_str().is_empty() => p,
        _ => Path::new("."),
    };
    let walked = walk_host_path(parent, false, true)
        .map_err(|e| format!("cannot check the folder of '{}': {e}", out_path.display()))?;
    // Names are compared without case, as a case-blind filesystem would.
    let lower =
        |parts: &[String]| -> Vec<String> { parts.iter().map(|s| s.to_lowercase()).collect() };
    for cache in all_computable_cache_dirs(opts.cache_dir.as_deref()) {
        let folder = walk_host_path(&cache, false, true)
            .map_err(|e| format!("cannot check the compile cache '{}': {e}", cache.display()))?;
        let Some(&nearest) = folder.chain.first() else {
            continue;
        };
        // A cache that exists holds the file when the way to it passes the cache. One not made
        // yet holds it when both ways leave the same existing folder and the file's way goes on
        // through every name of the cache's, since writing the file would make the cache.
        let inside = if folder.missing.is_empty() {
            walked.chain.contains(&nearest)
        } else {
            walked.chain.first() == Some(&nearest)
                && lower(&walked.missing).starts_with(&lower(&folder.missing))
        };
        if inside {
            return Ok(Some(cache));
        }
    }
    Ok(None)
}

fn compile_to_out(opts: &CompileOpts, wasm_path: &Path, out_path: &Path) -> u8 {
    match cache_holding(opts, out_path) {
        Ok(None) => {}
        Ok(Some(cache)) => {
            errln!(
                "error: --out '{}' is inside the compile cache '{}'; only wasiverse writes there, from a program it has checked",
                out_path.display(),
                cache.display()
            );
            return 2;
        }
        Err(e) => {
            errln!("error: {e}");
            return 2;
        }
    }
    let target = match opts.target.as_deref() {
        Some(t) => t.to_string(),
        None => match host_target_triple() {
            Some(t) => t.to_string(),
            None => {
                errln!("error: cannot determine target triple; pass --target <triple>");
                return 2;
            }
        },
    };
    let wasm_bytes = match std::fs::read(wasm_path) {
        Ok(b) => b,
        Err(e) => {
            errln!("error: cannot read '{}': {e}", wasm_path.display());
            return 1;
        }
    };
    // Compiling a file of the caller's own costs as much here as before a run, so it is held to
    // the same limits.
    if let Err(e) = check_wasm_limits(&wasm_bytes, &opts.limits) {
        errln!("error: {}", in_flag_words(&e));
        return 1;
    }
    let mut pool_cfg = PoolConfig::on_demand();
    pool_cfg.cpu_profile = opts.cpu_profile.clone();
    let cwasm = match SandboxEngine::precompile_for_target(&pool_cfg, &target, &wasm_bytes) {
        Ok(b) => b,
        Err(e) => {
            errln!("error: precompile for '{target}' failed: {e}");
            return 1;
        }
    };
    let compat = match SandboxEngine::engine_compat_hash_for_target(&pool_cfg, &target) {
        Ok(h) => h,
        Err(e) => {
            errln!("error: engine_compat_hash failed: {e}");
            return 1;
        }
    };
    if let Err(e) = write_atomic_private_file(out_path, &cwasm) {
        errln!("error: writing '{}' failed: {e}", out_path.display());
        return 1;
    }
    let cwasm_sha = sha256_hex(&cwasm);
    let written = if opts.json {
        outln!(
            "{}",
            serde_json::to_string_pretty(&json!({
                "out": out_path,
                "target": target,
                "cpu_profile": opts.cpu_profile,
                "size_bytes": cwasm.len(),
                "sha256": cwasm_sha,
                "engine_compat_hash": compat,
            }))
            .unwrap_or_default()
        )
    } else {
        outln!(
            "wrote {} ({} bytes, sha256={}, compat={})",
            out_path.display(),
            cwasm.len(),
            cwasm_sha,
            compat
        )
    };
    written.err().unwrap_or(0)
}
