#![forbid(unsafe_code)]
//! Session conformance driver: runs `conformance/sessions.json` through the `wasiverse` library's
//! front door, `open_session`, and prints one JSON row per case with the result of each step.
//! The other hosts' drivers print the same rows, and the runner compares them byte for byte.
//!
//! `session_driver --suite <file> [--catalog <file>] [--case <id>]...`. The store and the cache
//! are the default ones (`WASIVERSE_STORE`, `WASIVERSE_CACHE`); `--catalog` puts a catalog
//! of the caller's in place of the built-in one, over that same store and cache.

#[path = "../conformance_tools.rs"]
mod conformance_tools;
#[path = "../readme_tools.rs"]
mod readme_tools;

use conformance_tools::{GateCase, named_gate, named_tools};
use readme_tools::readme_tools;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use wasiverse::results::{Display, DisplayData, Results};
use wasiverse::{
    Catalog, Error, Grant, Session, SessionEnd, SessionOptions, Snapshot, TurnOptions, Wasiverse,
    WasiverseOptions,
};

#[derive(Deserialize)]
struct Suite {
    cases: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    id: String,
    program: String,
    #[serde(default)]
    tools: bool,
    #[serde(default)]
    readme_tools: bool,
    gate: Option<GateCase>,
    #[serde(default)]
    grants: Vec<GrantCase>,
    cwd: Option<String>,
    /// Python's results on: each turn's row carries its value and displays.
    #[serde(default)]
    results: bool,
    max_output_bytes: Option<usize>,
    steps: Vec<Step>,
}

#[derive(Deserialize)]
struct GrantCase {
    host: String,
    guest: String,
    #[serde(default)]
    writable: bool,
}

/// One step: open a session (from a snapshot when `from` names one), run a turn, take a
/// snapshot, or close. `session` names the session it acts on.
#[derive(Deserialize)]
struct Step {
    #[serde(default = "main_session")]
    session: String,
    open: Option<String>,
    from: Option<String>,
    turn: Option<String>,
    stdin: Option<String>,
    snapshot: Option<String>,
    #[serde(default)]
    close: bool,
}

fn main_session() -> String {
    "main".to_string()
}

/// The error's kind, by the name every library gives it, and its words as the library says them.
fn error_row(err: &Error) -> Value {
    let kind = match err {
        Error::UnknownProgram { .. } => "UnknownProgram",
        Error::NotDownloaded { .. } => "NotDownloaded",
        Error::NotSupported { .. } => "NotSupported",
        Error::SessionEnded { .. } => "SessionEnded",
        Error::SessionBusy { .. } => "SessionBusy",
        Error::SnapshotMismatch { .. } => "SnapshotMismatch",
        Error::SnapshotFailed { .. } => "SnapshotFailed",
        Error::ToolError { .. } => "ToolError",
        Error::ToolDenied { .. } => "ToolDenied",
        Error::Invalid { .. } => "Invalid",
        Error::InvalidState { .. } => "InvalidState",
        Error::Prepare { .. } => "Prepare",
        Error::InvalidGrant { .. } => "InvalidGrant",
        _ => "Error",
    };
    json!({ "error": kind, "message": err.to_string() })
}

fn options(case: &Case, root: &Path, from: Option<Snapshot>) -> SessionOptions {
    {
        let mut o = SessionOptions::default();
        o.grants = case
            .grants
            .iter()
            .map(|g| {
                let mut grant = Grant::read_only(root.join(&g.host), g.guest.clone());
                grant.writable = g.writable;
                grant
            })
            .collect();
        o.cwd = case.cwd.clone();
        o.tools = [
            (
                case.tools,
                named_tools as fn() -> Vec<wasiverse::tools::Tool>,
            ),
            (case.readme_tools, readme_tools),
        ]
        .into_iter()
        .filter(|(wanted, _)| *wanted)
        .flat_map(|(_, make)| make())
        .collect();
        o.gate = case.gate.as_ref().map(named_gate);
        o.snapshot = from;
        o.results = if case.results {
            Results::Values
        } else {
            Results::Off
        };
        o.max_output_bytes = case
            .max_output_bytes
            .or(SessionOptions::default().max_output_bytes);
        o
    }
}

/// A display's plain text, as a row shows it.
fn plain(display: &Display) -> Value {
    match display.get("text/plain") {
        Some(DisplayData::Text(t)) => Value::from(t.as_str()),
        _ => Value::Null,
    }
}

fn with_ended(mut row: Map<String, Value>, session: &Session) -> Value {
    if let Some(reason) = session.ended_reason() {
        row.insert("ended".into(), Value::from(reason.as_str()));
    }
    Value::Object(row)
}

fn text(bytes: &[u8]) -> Value {
    Value::from(String::from_utf8_lossy(bytes).into_owned())
}

struct Run<'a> {
    wv: &'a Wasiverse,
    case: &'a Case,
    root: &'a Path,
    sessions: BTreeMap<String, Session>,
    snapshots: BTreeMap<String, Snapshot>,
}

impl Run<'_> {
    fn step(&mut self, step: &Step) -> Value {
        if let Some(program) = &step.open {
            // An empty name opens the case's own program.
            let program = if program.is_empty() {
                &self.case.program
            } else {
                program
            };
            let from = match &step.from {
                Some(name) => match self.snapshots.get(name) {
                    Some(image) => Some(image.clone()),
                    None => return json!({ "error": "Driver", "message": "no such snapshot" }),
                },
                None => None,
            };
            let opts = options(self.case, self.root, from);
            return match self.wv.open_session(program, opts) {
                Ok(s) => {
                    self.sessions.insert(step.session.clone(), s);
                    json!({ "opened": true })
                }
                Err(e) => error_row(&e),
            };
        }
        let Some(session) = self.sessions.get_mut(&step.session) else {
            return json!({ "error": "Driver", "message": "no such session" });
        };
        if let Some(code) = &step.turn {
            let mut opts = TurnOptions::default();
            opts.stdin = step.stdin.clone().unwrap_or_default().into_bytes();
            return match session.run(code, opts) {
                Ok(done) => {
                    let mut row = Map::new();
                    row.insert("status".into(), json!(done.exit_code));
                    row.insert("stdout".into(), text(&done.stdout));
                    row.insert("stderr".into(), text(&done.stderr));
                    if let Some(trap) = &done.stopped {
                        row.insert("stopped".into(), Value::from(trap.as_str()));
                    }
                    if self.case.results {
                        row.insert(
                            "value".into(),
                            done.value.as_ref().map_or(Value::Null, plain),
                        );
                        let shown: Vec<Value> = done.displays.iter().map(plain).collect();
                        row.insert("displays".into(), Value::from(shown));
                        row.insert("cut".into(), Value::from(done.displays_truncated));
                    }
                    with_ended(row, session)
                }
                Err(e) => error_row(&e),
            };
        }
        if let Some(name) = &step.snapshot {
            return match session.snapshot() {
                Ok(image) => {
                    self.snapshots.insert(name.clone(), image);
                    json!({ "snapshot": true })
                }
                Err(e) => error_row(&e),
            };
        }
        if step.close {
            session.close();
            let ended = session.ended_reason();
            return json!({ "ended": ended.as_ref().map(SessionEnd::as_str) });
        }
        json!({ "error": "Driver", "message": "a step names no action" })
    }
}

fn front_door(manifest: Option<&str>) -> Result<Wasiverse, String> {
    let Some(path) = manifest else {
        return Wasiverse::new().map_err(|e| e.to_string());
    };
    let text = std::fs::read_to_string(path).map_err(|e| format!("cannot read {path}: {e}"))?;
    let catalog = Catalog::from_toml_str(&text).map_err(|e| format!("{path}: {e}"))?;
    Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.catalog = Some(catalog);
        o
    })
    .map_err(|e| e.to_string())
}

fn main() {
    let mut words = std::env::args().skip(1);
    let (mut suite, mut manifest, mut only) = (None, None, Vec::new());
    while let Some(word) = words.next() {
        match (word.as_str(), words.next()) {
            ("--suite", Some(v)) => suite = Some(PathBuf::from(v)),
            ("--catalog", Some(v)) => manifest = Some(v),
            ("--case", Some(v)) => only.push(v),
            _ => {
                eprintln!("usage: session_driver --suite FILE [--catalog FILE] [--case ID]...");
                std::process::exit(2);
            }
        }
    }
    let Some(suite_path) = suite else {
        eprintln!("usage: session_driver --suite FILE [--catalog FILE] [--case ID]...");
        std::process::exit(2);
    };
    let text = std::fs::read_to_string(&suite_path).expect("the suite file");
    let suite: Suite = serde_json::from_str(&text).expect("a session suite");
    let root = suite_path.parent().unwrap_or(Path::new(".")).to_path_buf();
    let wv = match front_door(manifest.as_deref()) {
        Ok(wv) => wv,
        Err(e) => {
            eprintln!("error: {e}");
            std::process::exit(1);
        }
    };
    let mut rows = Vec::new();
    for case in &suite.cases {
        if !only.is_empty() && !only.contains(&case.id) {
            continue;
        }
        let mut run = Run {
            wv: &wv,
            case,
            root: &root,
            sessions: BTreeMap::new(),
            snapshots: BTreeMap::new(),
        };
        let steps: Vec<Value> = case.steps.iter().map(|s| run.step(s)).collect();
        for (_, s) in std::mem::take(&mut run.sessions) {
            s.close();
        }
        rows.push(json!({ "id": case.id, "steps": steps }));
    }
    println!(
        "{}",
        serde_json::to_string(&json!({ "results": rows })).unwrap()
    );
}
