#![forbid(unsafe_code)]
//! What a session's turn does with the writes of a file still open on a mount the caller serves.
//! A program that ends itself, by `proc_exit`, by quitting, or by an exit in its shutdown, hands
//! them over, as a run's exit does. Only a stop, at a limit, a trap, or a close while the program
//! runs, throws them away. The record of a turn that returns names them.

use std::path::Path;
use std::sync::{Arc, Mutex};
use tempfile::TempDir;
use wasiverse::{Cache, WasiverseOptions};
use wasiverse::{
    Errno, FsError, FsReply, FsRequest, HandleFileProvider, Mount, MountSource, SessionOptions,
    TurnOptions, Wasiverse,
};
use wasiverse_catalog::sha256_hex;

/// The session program the checks of the Node library share. Its turn opens `/work/out.txt`,
/// writes "saved", and then ends as the turn's first byte says: `n` returns, `x` calls
/// `proc_exit(3)`, `q` quits, `s` quits with a shutdown that calls `proc_exit(0)`, `t` traps,
/// and any other byte spins.
fn scribe() -> Vec<u8> {
    let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../wasiverse-node/test/fixtures/session_scribe.wat");
    wat::parse_file(path).unwrap()
}

/// A mount that keeps each write and logs what reaches it: a sync, and each close with whether
/// it keeps the file's writes.
#[derive(Default)]
struct Kept(Mutex<Vec<String>>);

impl HandleFileProvider for Kept {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let mut log = self.0.lock().unwrap();
        match request {
            FsRequest::Open { .. } => Ok(FsReply::Opened(wasiverse::OpenedHandle {
                handle: 1,
                stat: wasiverse::FileStat::regular(1, 0, 0),
            })),
            FsRequest::StatHandle { .. } => {
                Ok(FsReply::Stat(wasiverse::FileStat::regular(1, 0, 0)))
            }
            FsRequest::Write { data, .. } => Ok(FsReply::Written(data.len() as u64)),
            FsRequest::Sync { .. } => {
                log.push("sync".to_string());
                Ok(FsReply::Unit)
            }
            FsRequest::Close { commit, .. } => {
                log.push(format!("close keeps={commit}"));
                Ok(FsReply::Unit)
            }
            _ => Err(FsError::errno(Errno::NoSys)),
        }
    }
}

fn front_door(store: &Path) -> Wasiverse {
    let scribe = scribe();
    let toml = format!(
        r#"schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "scribe"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "scribe 1.0"
tools = false
sessions = true
snapshots = false

[[programs.files]]
role = "reactor"
asset_name = "scribe.wasm"
local_path = "scribe/scribe.wasm"
size_bytes = {size}
sha256 = "{sha}"
"#,
        size = scribe.len(),
        sha = sha256_hex(&scribe),
    );
    let dir = store.join("v0.1.0").join("scribe");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("scribe.wasm"), &scribe).unwrap();
    Wasiverse::with_options(WasiverseOptions {
        store: Some(store.to_path_buf()),
        catalog: Some(wasiverse::Catalog::from_toml_str(&toml).unwrap()),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap()
}

/// Run one turn of `code` in a new session over a `Kept` mount, then close the session. Gives
/// the turn's exit code, whether it was stopped, the causes its record gives, and what reached
/// the mount.
fn turn(code: &str, opts: TurnOptions) -> (Option<u8>, bool, Vec<String>, Vec<String>) {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let kept = Arc::new(Kept::default());
    let session = wv
        .open_session(
            "scribe",
            SessionOptions {
                mounts: vec![Mount {
                    sandbox_path: "/work".to_string(),
                    writable: true,
                    source: MountSource::Provider(kept.clone()),
                }],
                ..SessionOptions::default()
            },
        )
        .unwrap();
    let done = session.run(code, opts).unwrap();
    session.close();
    let causes = done
        .files
        .refused
        .iter()
        .map(|r| format!("{} {:?} {} {}", r.method, r.errno, r.at, r.cause))
        .collect();
    let log = kept.0.lock().unwrap().clone();
    (done.exit_code, done.stopped.is_some(), causes, log)
}

#[test]
fn a_turn_that_ends_itself_hands_its_open_files_writes_over() {
    // An exit closes the files. A quit hands their writes over in the turn, by a sync, before
    // any shutdown runs, and the shutdown's close keeps what came after.
    for (code, exit_code, kept) in [
        ("x", 3, &["close keeps=true"][..]),
        ("q", 7, &["sync", "close keeps=true"][..]),
        ("s", 7, &["sync", "close keeps=true"][..]),
    ] {
        let (exit, stopped, causes, log) = turn(code, TurnOptions::default());
        assert_eq!((exit, stopped), (Some(exit_code), false), "{code}");
        assert_eq!(causes, Vec::<String>::new(), "{code}");
        assert_eq!(log, kept, "{code}");
    }
}

#[test]
fn a_turn_that_returns_syncs_its_open_files_and_the_close_keeps_them() {
    let (exit, stopped, causes, log) = turn("n", TurnOptions::default());
    assert_eq!((exit, stopped), (Some(0), false));
    assert_eq!(causes, Vec::<String>::new());
    assert_eq!(log, ["sync", "close keeps=true"]);
}

#[test]
fn a_stopped_turn_throws_its_open_files_writes_away_and_names_them() {
    let fuel = TurnOptions {
        max_fuel: Some(Some(2_000_000)),
        ..TurnOptions::default()
    };
    for (code, opts) in [("f", fuel), ("t", TurnOptions::default())] {
        let (exit, stopped, causes, log) = turn(code, opts);
        assert_eq!((exit, stopped), (None, true), "{code}");
        assert_eq!(causes, ["close Canceled exit stopped"], "{code}");
        assert_eq!(log, ["close keeps=false"], "{code}");
    }
}

/// A `Kept` mount that also says, once, when the program first writes.
struct Watched {
    kept: Arc<Kept>,
    wrote: Mutex<Option<std::sync::mpsc::Sender<()>>>,
}

impl HandleFileProvider for Watched {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let is_write = matches!(request, FsRequest::Write { .. });
        let reply = self.kept.serve(request);
        if is_write && let Some(wrote) = self.wrote.lock().unwrap().take() {
            let _ = wrote.send(());
        }
        reply
    }
}

#[test]
fn a_close_during_a_turn_stops_it_and_throws_its_open_files_writes_away() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let kept = Arc::new(Kept::default());
    let (wrote, written) = std::sync::mpsc::channel();
    let session = Arc::new(
        wv.open_session(
            "scribe",
            SessionOptions {
                mounts: vec![Mount {
                    sandbox_path: "/work".to_string(),
                    writable: true,
                    source: MountSource::Provider(Arc::new(Watched {
                        kept: kept.clone(),
                        wrote: Mutex::new(Some(wrote)),
                    })),
                }],
                ..SessionOptions::default()
            },
        )
        .unwrap(),
    );
    let running = Arc::clone(&session);
    let turn = std::thread::spawn(move || running.run("z", TurnOptions::default()));
    written.recv().unwrap();
    session.close();
    let _ = turn.join().unwrap();
    assert_eq!(session.ended_reason().as_deref(), Some("closed"));
    assert_eq!(session.shutdown_outcome(), Some("skipped"));
    assert_eq!(*kept.0.lock().unwrap(), ["close keeps=false"]);
}

#[test]
fn a_dropped_session_is_closed_and_hands_its_open_files_writes_over() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let kept = Arc::new(Kept::default());
    let session = wv
        .open_session(
            "scribe",
            SessionOptions {
                mounts: vec![Mount {
                    sandbox_path: "/work".to_string(),
                    writable: true,
                    source: MountSource::Provider(kept.clone()),
                }],
                ..SessionOptions::default()
            },
        )
        .unwrap();
    session.run("n", TurnOptions::default()).unwrap();
    drop(session);
    assert_eq!(*kept.0.lock().unwrap(), ["sync", "close keeps=true"]);
}
