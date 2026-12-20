#![forbid(unsafe_code)]
//! `wasiverse verify` subcommand checking staged program SHA-256 digests and `.cwasm` cache integrity.

use crate::args::{
    load_manifest, next_val, resolve_cache_config, resolve_selected_programs, resolve_store_dir,
};
use crate::output::{self, errln, outln};
use serde_json::json;

const VERIFY_USAGE: &str = "Usage: wasiverse verify [--programs <csv> | --all] [--store <path>] [--cache-dir <path>] [--system-cache] [--cache] [--catalog <path>] [--json]

Checks staged program files against the catalog, and with --cache checks compiled cache entries
against their records. An entry whose bytes match its record but whose stamp names another file is
listed under copied, not counted as verified: a default run compiles it again, and it is used only
when the caller trusts copies. Exit status is 0 when no entry is corrupted or missing a record (even
when copies are listed), and 1 otherwise.";
use std::path::PathBuf;
use wasiverse::internal::{ArtifactStore, PoolConfig, SandboxEngine};

struct VerifyOpts {
    programs: Option<String>,
    all: bool,
    dir: Option<PathBuf>,
    cache_dir: Option<PathBuf>,
    system_cache: bool,
    cache: bool,
    manifest: Option<PathBuf>,
    json: bool,
    help: bool,
}

fn parse_verify_args(args: &[String]) -> Result<VerifyOpts, String> {
    let mut opts = VerifyOpts {
        programs: None,
        all: false,
        dir: None,
        cache_dir: None,
        system_cache: false,
        cache: false,
        manifest: None,
        json: false,
        help: false,
    };
    let mut idx = 0;
    while idx < args.len() {
        match args[idx].as_str() {
            "-h" | "--help" => opts.help = true,
            "--all" => opts.all = true,
            "--system-cache" => opts.system_cache = true,
            "--cache" => opts.cache = true,
            "--json" => opts.json = true,
            "--programs" => opts.programs = Some(next_val(args, &mut idx, "--programs")?),
            "--store" => opts.dir = Some(PathBuf::from(next_val(args, &mut idx, "--store")?)),
            "--cache-dir" => {
                opts.cache_dir = Some(PathBuf::from(next_val(args, &mut idx, "--cache-dir")?))
            }
            "--catalog" => {
                opts.manifest = Some(PathBuf::from(next_val(args, &mut idx, "--catalog")?))
            }
            other => return Err(format!("unknown option '{other}' for verify")),
        }
        idx += 1;
    }
    Ok(opts)
}

pub fn cmd_verify(args: &[String]) -> u8 {
    let opts = match parse_verify_args(args) {
        Ok(o) => o,
        Err(e) => {
            errln!("error: {e}\n{VERIFY_USAGE}");
            return 2;
        }
    };
    if opts.help {
        return output::out_line(VERIFY_USAGE).err().unwrap_or(0);
    }
    let mut ok = true;
    let mut program_reports = Vec::new();
    if opts.programs.is_some() || opts.all {
        if !verify_staged_programs(&opts, &mut program_reports) {
            ok = false;
        }
    } else if !opts.cache {
        errln!("error: specify --programs <csv>, --all, and/or --cache");
        return 2;
    }
    let cache_report = if opts.cache {
        match verify_cache(&opts) {
            Ok((rep, clean)) => {
                if !clean {
                    ok = false;
                }
                Some(rep)
            }
            Err(e) => {
                ok = false;
                Some(json!({ "ok": false, "error": e }))
            }
        }
    } else {
        None
    };
    if let Err(code) = emit_verify_output(&opts, ok, &program_reports, cache_report.as_ref()) {
        return code;
    }
    if ok { 0 } else { 1 }
}

fn verify_staged_programs(opts: &VerifyOpts, reports: &mut Vec<serde_json::Value>) -> bool {
    let (manifest, _) = match load_manifest(opts.manifest.as_deref()) {
        Ok(m) => m,
        Err(e) => {
            reports.push(json!({ "ok": false, "error": e }));
            return false;
        }
    };
    let selected = match resolve_selected_programs(&manifest, opts.programs.as_deref(), opts.all) {
        Ok(s) => s,
        Err(e) => {
            reports.push(json!({ "ok": false, "error": e }));
            return false;
        }
    };
    let store_dir = match resolve_store_dir(opts.dir.as_deref()) {
        Ok(d) => d,
        Err(e) => {
            reports.push(json!({ "ok": false, "error": e }));
            return false;
        }
    };
    let store = ArtifactStore::new(store_dir, manifest);
    let mut all_ok = true;
    for name in selected {
        match store.verify_program_readonly(&name) {
            Ok(files) => reports.push(json!({
                "program": name,
                "ok": true,
                "file_count": files.len(),
            })),
            Err(e) => {
                all_ok = false;
                reports.push(json!({
                    "program": name,
                    "ok": false,
                    "error": e.to_string(),
                }));
            }
        }
    }
    all_ok
}

fn verify_cache(opts: &VerifyOpts) -> Result<(serde_json::Value, bool), String> {
    let cache_cfg = resolve_cache_config(opts.cache_dir.as_deref(), opts.system_cache)?;
    let engine = SandboxEngine::new(PoolConfig::on_demand(), cache_cfg)
        .map_err(|e| format!("engine init failed: {e}"))?;
    let rep = engine
        .module_cache()
        .verify_cache_integrity()
        .map_err(|e| format!("cache integrity check failed: {e}"))?;
    // A copied cache whose digests match is a supported setup when the caller trusts copies, so
    // exit status stays 0 while copied entries are listed on their own and never counted verified.
    let clean = rep.corrupted.is_empty() && rep.missing_sidecar == 0;
    let val = json!({
        "ok": clean,
        "total_files": rep.total_files,
        "verified_with_sidecar": rep.verified_with_sidecar,
        "copied": rep.copied,
        "missing_sidecar": rep.missing_sidecar,
        "corrupted": rep.corrupted.iter().map(|(f, msg)| json!({"file": f, "error": msg})).collect::<Vec<_>>(),
    });
    Ok((val, clean))
}

fn emit_verify_output(
    opts: &VerifyOpts,
    ok: bool,
    program_reports: &[serde_json::Value],
    cache_report: Option<&serde_json::Value>,
) -> Result<(), u8> {
    if opts.json {
        return outln!(
            "{}",
            serde_json::to_string_pretty(&json!({
                "ok": ok,
                "programs": program_reports,
                "cache": cache_report,
            }))
            .unwrap_or_default()
        );
    }
    for row in program_reports {
        if row["ok"].as_bool() == Some(true) {
            outln!("ok: program {}", row["program"].as_str().unwrap_or(""))?;
        } else {
            errln!(
                "FAIL: program {}: {}",
                row["program"].as_str().unwrap_or(""),
                row["error"].as_str().unwrap_or("verification failed")
            );
        }
    }
    if let Some(c) = cache_report {
        if c["ok"].as_bool() == Some(true) {
            let copied = c["copied"].as_array().map(Vec::as_slice).unwrap_or(&[]);
            if copied.is_empty() {
                outln!(
                    "ok: cache ({} files, {} verified with sidecar, 0 copied)",
                    c["total_files"],
                    c["verified_with_sidecar"]
                )?;
            } else {
                outln!(
                    "ok: cache ({} files, {} verified with sidecar, {} copied; a default run compiles these again and uses them only when the caller trusts copies)",
                    c["total_files"],
                    c["verified_with_sidecar"],
                    copied.len()
                )?;
                for entry in copied {
                    outln!("  copy: {}", entry.as_str().unwrap_or(""))?;
                }
            }
        } else {
            errln!("FAIL: cache integrity check found corruption: {c}");
        }
    }
    Ok(())
}
