#![forbid(unsafe_code)]
//! Snapshot driver: carries a snapshot file between this library and another, through the
//! `wasiverse` library's public calls alone, and prints one JSON object of what it saw.
//!
//! `snapshot_driver load <file> <run-code> <turn-code>` loads and checks the file, then prints
//! its origin, a run of `python -c <run-code>` started from it, and one session turn of
//! `<turn-code>` started from it. `snapshot_driver make <file> <code>` makes a snapshot of the
//! `python` program from `<code>`, saves it to `<file>`, and prints its origin. The store and the
//! cache are the default ones (`WASIVERSE_STORE`, `WASIVERSE_CACHE`).

use serde_json::{Value, json};
use std::path::Path;
use wasiverse::{
    Completed, Error, RunOptions, SessionOptions, Snapshot, SnapshotOrigin, TurnOptions, Wasiverse,
};

const USAGE: &str =
    "usage: snapshot_driver load FILE RUN-CODE TURN-CODE | snapshot_driver make FILE CODE";

/// Every field of the origin, by the name Python gives it.
fn origin_of(snapshot: &Snapshot) -> Value {
    let o: &SnapshotOrigin = snapshot.origin();
    json!({
        "program": o.program,
        "made_from": o.made_from,
        "code": o.code,
        "code_sha256": o.code_sha256,
        "code_fuel_used": o.code_fuel_used,
        "memory_bytes": o.memory_bytes,
        "memory_sha256": o.memory_sha256,
        "home": o.home,
        "sandbox_paths": o.sandbox_paths,
        "env_names": o.env_names,
        "wasm_sha256": o.wasm_sha256,
        "library_sha256": o.library_sha256,
        "wasiverse_version": o.wasiverse_version,
        "made_at": o.made_at,
        "parent_memory_sha256": o.parent_memory_sha256,
    })
}

fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

fn turn_row(done: &Completed) -> Value {
    json!([done.exit_code, text(&done.stdout)])
}

fn load(wv: &Wasiverse, file: &str, run_code: &str, turn_code: &str) -> Result<Value, Error> {
    let snapshot = Snapshot::load(Path::new(file))?;
    wv.check_snapshot(&snapshot)?;
    let mut run_opts = RunOptions::default();
    run_opts.snapshot = Some(snapshot.clone());
    let done = wv.run("python", &["-c", run_code], run_opts)?;
    let mut session_opts = SessionOptions::default();
    session_opts.snapshot = Some(snapshot.clone());
    let session = wv.open_session("python", session_opts)?;
    let turn = session.run(turn_code, TurnOptions::default());
    session.close();
    let turn = turn?;
    Ok(json!({
        "origin": origin_of(&snapshot),
        "run": [done.exit_code, text(&done.stdout), done.snapshot_memory_sha256],
        "turn": turn_row(&turn),
    }))
}

fn make(wv: &Wasiverse, file: &str, code: &str) -> Result<Value, Error> {
    let snapshot = wv.make_snapshot("python", code, SessionOptions::default())?;
    snapshot.save(Path::new(file))?;
    Ok(json!({ "origin": origin_of(&snapshot) }))
}

fn main() {
    let words: Vec<String> = std::env::args().skip(1).collect();
    let words: Vec<&str> = words.iter().map(String::as_str).collect();
    let wv = match Wasiverse::new() {
        Ok(wv) => wv,
        Err(e) => {
            eprintln!("error: {e}");
            std::process::exit(1);
        }
    };
    let out = match words.as_slice() {
        ["load", file, run_code, turn_code] => load(&wv, file, run_code, turn_code),
        ["make", file, code] => make(&wv, file, code),
        _ => {
            eprintln!("{USAGE}");
            std::process::exit(2);
        }
    };
    match out {
        Ok(value) => println!("{value}"),
        Err(e) => {
            eprintln!("error: {e}");
            std::process::exit(1);
        }
    }
}
