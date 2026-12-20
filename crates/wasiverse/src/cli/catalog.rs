#![forbid(unsafe_code)]
//! `wasiverse catalog` subcommand printing tier-sorted programs, aliases, roles, and sizes, and
//! `wasiverse manual` printing the compiled-in manual of one catalog name.

use crate::args::{format_bytes, load_manifest, next_val};
use crate::output::{self, errln};
use serde_json::json;
use std::path::PathBuf;
use wasiverse_catalog::{
    ArtifactFile, CatalogManifest, ExecModel, ProgramEntry, current_host_platform,
};

const CATALOG_USAGE: &str = "Usage: wasiverse catalog [--json] [--catalog <path>]";
const MANUAL_USAGE: &str = "Usage: wasiverse manual <name>";

/// The files a download fetches on this machine: every platform-independent file and the one
/// precompiled module for this host's portable profile, when the program has a primary file and
/// the catalog pins a matching module.
fn host_files(entry: &ProgramEntry) -> impl Iterator<Item = &ArtifactFile> {
    let precompiled = entry
        .primary_guest_file()
        .and_then(|_| entry.precompiled_for(current_host_platform(), "portable"));
    entry
        .files
        .iter()
        .filter(|f| f.role != "cwasm")
        .chain(precompiled)
}

fn host_download_bytes(entry: &ProgramEntry) -> u64 {
    host_files(entry)
        .map(|f| f.compressed_size_bytes.unwrap_or(f.size_bytes))
        .fold(0u64, u64::saturating_add)
}

fn host_unpacked_bytes(entry: &ProgramEntry) -> u64 {
    host_files(entry)
        .map(|f| f.size_bytes)
        .fold(0u64, u64::saturating_add)
}

fn host_roles(entry: &ProgramEntry) -> Vec<&str> {
    let mut roles: Vec<&str> = host_files(entry).map(|f| f.role.as_str()).collect();
    roles.sort_unstable();
    roles.dedup();
    roles
}

pub fn cmd_catalog(args: &[String]) -> u8 {
    let mut json_mode = false;
    let mut manifest_path: Option<PathBuf> = None;
    let mut idx = 0;
    while idx < args.len() {
        match args[idx].as_str() {
            "-h" | "--help" => {
                return output::out_line(CATALOG_USAGE).err().unwrap_or(0);
            }
            "--json" => json_mode = true,
            "--catalog" => match next_val(args, &mut idx, "--catalog") {
                Ok(v) => manifest_path = Some(PathBuf::from(v)),
                Err(e) => {
                    errln!("error: {e}");
                    return 2;
                }
            },
            other => {
                errln!("error: unknown option '{other}' for catalog\n{CATALOG_USAGE}");
                return 2;
            }
        }
        idx += 1;
    }
    let (manifest, _) = match load_manifest(manifest_path.as_deref()) {
        Ok(m) => m,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    let written = if json_mode {
        print_catalog_json(&manifest)
    } else {
        print_catalog_table(&manifest, false)
    };
    written.err().unwrap_or(0)
}

/// Print the tier-sorted catalog table to stdout (or stderr when printing a usage hint).
pub fn print_catalog_table(manifest: &CatalogManifest, to_stderr: bool) -> Result<(), u8> {
    let mut lines = Vec::new();
    lines.push(format!(
        "{:<10} {:<4} {:<10} {:<10} {:<10} {:<24} {}",
        "PROGRAM", "TIER", "MODEL", "DOWNLOAD", "UNPACKED", "ALIASES", "ROLES"
    ));
    for p in manifest.programs_by_tier() {
        let model = match p.exec_model {
            ExecModel::Command => "command",
            ExecModel::Reactor => "reactor",
        };
        let dl = format_bytes(host_download_bytes(p));
        let unp = format_bytes(host_unpacked_bytes(p));
        let aliases = if p.aliases.is_empty() {
            "-".to_string()
        } else {
            p.aliases.join(",")
        };
        let roles = host_roles(p);
        let role_str = if roles.is_empty() {
            "-".to_string()
        } else {
            roles.join(",")
        };
        lines.push(format!(
            "{:<10} {:<4} {:<10} {:<10} {:<10} {:<24} {}",
            p.name, p.tier, model, dl, unp, aliases, role_str
        ));
    }
    let mut body = lines.join("\n");
    body.push('\n');
    if to_stderr {
        output::err(body.as_bytes())
    } else {
        output::out(body.as_bytes())
    }
}

fn print_catalog_json(manifest: &CatalogManifest) -> Result<(), u8> {
    let items: Vec<serde_json::Value> = manifest
        .programs_by_tier()
        .into_iter()
        .map(|p| {
            let roles = host_roles(p);
            json!({
                "name": p.name,
                "tier": p.tier,
                "version": p.version,
                "license": p.license,
                "exec_model": match p.exec_model {
                    ExecModel::Command => "command",
                    ExecModel::Reactor => "reactor",
                },
                "aliases": p.aliases,
                "roles": roles,
                "download_bytes": host_download_bytes(p),
                "unpacked_bytes": host_unpacked_bytes(p),
                "tools": p.tools,
                "sessions": p.sessions,
                "snapshots": p.snapshots,
                "description": p.description,
            })
        })
        .collect();
    let payload = json!({
        "schema_version": manifest.schema_version,
        "release_tag": manifest.release_tag,
        "wasmtime_version": manifest.wasmtime_version,
        "programs": items,
    });
    output::out_line(&serde_json::to_string_pretty(&payload).unwrap_or_default())
}

/// Print the manual of any catalog name; an unknown name lists every name and exits 2.
pub fn cmd_manual(args: &[String]) -> u8 {
    let name = match args {
        [flag] if flag == "-h" || flag == "--help" => {
            return output::out_line(MANUAL_USAGE).err().unwrap_or(0);
        }
        [name] => name.as_str(),
        _ => {
            errln!("{MANUAL_USAGE}");
            return 2;
        }
    };
    let manifest = match CatalogManifest::embedded() {
        Ok(m) => m,
        Err(e) => {
            errln!("error: failed to parse the built-in catalog: {e}");
            return 1;
        }
    };
    match manifest.manual(name) {
        Some(text) => output::out(text.as_bytes()).err().unwrap_or(0),
        None => {
            let names: Vec<&str> = manifest.alias_map().keys().copied().collect();
            errln!(
                "error: unknown name '{name}'; known names: {}",
                names.join(", ")
            );
            2
        }
    }
}
