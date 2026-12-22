#![forbid(unsafe_code)]
//! `wasiverse packages <program>`: list the packages a program carries without starting a program.
//! The listing is the library's ([`wasiverse::listing`]); this module reads the options and
//! prints it.

use crate::args::{load_manifest, next_val, resolve_store_dir};
use crate::output::{self, errln, outln};
use serde_json::json;
use std::path::PathBuf;
use wasiverse::Error;
use wasiverse::Package;
use wasiverse::internal::{ArtifactStore, listing};

const USAGE: &str =
    "Usage: wasiverse packages <program> [--json] [--store <path>] [--catalog <path>]";

pub fn cmd_packages(args: &[String]) -> u8 {
    let mut json_mode = false;
    let mut dir: Option<PathBuf> = None;
    let mut manifest_path: Option<PathBuf> = None;
    let mut program: Option<&str> = None;
    let mut idx = 0;
    while idx < args.len() {
        let parsed = match args[idx].as_str() {
            "-h" | "--help" => return output::out_line(USAGE).err().unwrap_or(0),
            "--json" => {
                json_mode = true;
                Ok(())
            }
            "--store" => next_val(args, &mut idx, "--store").map(|v| dir = Some(PathBuf::from(v))),
            "--catalog" => next_val(args, &mut idx, "--catalog")
                .map(|v| manifest_path = Some(PathBuf::from(v))),
            word if !word.starts_with('-') && program.is_none() => {
                program = Some(word);
                Ok(())
            }
            word if !word.starts_with('-') => {
                Err(format!("unexpected argument '{word}' for packages"))
            }
            other => Err(format!("unknown option '{other}' for packages")),
        };
        if let Err(e) = parsed {
            errln!("error: {e}\n{USAGE}");
            return 2;
        }
        idx += 1;
    }
    let Some(program) = program else {
        errln!("{USAGE}");
        return 2;
    };
    let found = match load_and_list(program, dir, manifest_path) {
        Ok(found) => found,
        Err((code, message)) => {
            errln!("error: {message}");
            return code;
        }
    };
    let written = if json_mode {
        let rows: Vec<_> = found
            .iter()
            .map(|p| json!({"name": p.name, "version": p.version, "imports": p.imports}))
            .collect();
        outln!("{}", json!({ "packages": rows }))
    } else {
        let text: String = found.iter().map(|p| format!("{p}\n")).collect();
        output::out(text.as_bytes())
    };
    written.err().unwrap_or(0)
}

fn load_and_list(
    program: &str,
    dir: Option<PathBuf>,
    manifest_path: Option<PathBuf>,
) -> Result<Vec<Package>, (u8, String)> {
    let (manifest, _) = load_manifest(manifest_path.as_deref()).map_err(|e| (1, e))?;
    listing::check_listed(&manifest, program).map_err(|e| (2, e.to_string()))?;
    let store = ArtifactStore::new(
        resolve_store_dir(dir.as_deref()).map_err(|e| (1, e))?,
        manifest,
    );
    listing::packages(&store, program).map_err(|e| match e {
        Error::NotDownloaded { .. } => (
            3,
            "Python's files are not downloaded; run 'wasiverse download python'".to_string(),
        ),
        Error::Prepare {
            step: wasiverse::PrepareStep::Verify,
            ..
        } => (3, e.to_string()),
        Error::Prepare { reason, .. } => (1, reason),
        other => (1, other.to_string()),
    })
}
