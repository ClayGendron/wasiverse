#![forbid(unsafe_code)]
//! What a session's turn does with the writes of a file still open on a mount the caller serves.
//! A program that ends itself, by `proc_exit`, by quitting, or by an exit in its shutdown, hands
//! them over, as a run's exit does. Only a stop, at a limit, a trap, or a close while the program
//! runs, throws them away. The record of a turn that returns names them.

use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering as AtomicOrdering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tempfile::TempDir;
use wasiverse::{
    Answer, Errno, Event, FsError, FsReply, FsRequest, HandleFileProvider, Mount, MountSource,
    Next, Session, SessionOptions, TurnOptions, Wasiverse,
};
use wasiverse::{Cache, WasiverseOptions};
use wasiverse::{CancelHandle, SessionEnd, ShutdownOutcome, StopReason};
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
        assert_eq!(causes, ["close Canceled end stopped"], "{code}");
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
    assert_eq!(session.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(session.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
    assert_eq!(*kept.0.lock().unwrap(), ["close keeps=false"]);
}

#[test]
fn a_turn_stopped_before_it_starts_ends_the_session_and_closes_the_files_left_open() {
    // A cancel set before the turn, or no fuel at all, stops the turn before its code runs.
    // Like any stopped turn it ends the session, its shutdown skipped, and the file an earlier
    // turn left open is closed without the writes the mount was not yet given. The earlier
    // turn's own writes reached the mount by a sync as that turn ended.
    let cancel = CancelHandle::new();
    cancel.cancel();
    let cancelled = TurnOptions {
        cancel: Some(cancel),
        ..TurnOptions::default()
    };
    let no_fuel = TurnOptions {
        max_fuel: Some(Some(0)),
        ..TurnOptions::default()
    };
    for (opts, stop, fuel) in [
        (cancelled, StopReason::Cancelled, None),
        (no_fuel, StopReason::OutOfFuel, Some(0)),
    ] {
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
        let first = session.run("n", TurnOptions::default()).unwrap();
        assert_eq!((first.exit_code, first.stopped), (Some(0), None));
        let done = session.run("n", opts).unwrap();
        assert_eq!(
            (done.exit_code, done.stopped, done.fuel_used),
            (None, Some(stop.clone()), fuel)
        );
        assert!(done.files.refused.is_empty(), "{:?}", done.files.refused);
        assert_eq!(
            session.ended_reason(),
            Some(SessionEnd::Stopped(stop.clone()))
        );
        assert_eq!(session.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
        let next = session.run("n", TurnOptions::default());
        assert!(
            matches!(&next, Err(wasiverse::Error::SessionEnded { reason }) if *reason == stop.to_string()),
            "{next:?}"
        );
        assert_eq!(
            *kept.0.lock().unwrap(),
            ["sync", "close keeps=false"],
            "{stop}"
        );
    }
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

/// A `Kept` mount that notes the thread of each call and the most calls it held at once, and
/// can be slowed on a write.
#[derive(Default)]
struct Probe {
    kept: Kept,
    threads: Mutex<Vec<std::thread::ThreadId>>,
    active: AtomicUsize,
    most: AtomicUsize,
    slow_write: Mutex<Option<Duration>>,
}

impl HandleFileProvider for Probe {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let now = self.active.fetch_add(1, AtomicOrdering::SeqCst) + 1;
        self.most.fetch_max(now, AtomicOrdering::SeqCst);
        self.threads
            .lock()
            .unwrap()
            .push(std::thread::current().id());
        if matches!(request, FsRequest::Write { .. })
            && let Some(slow) = *self.slow_write.lock().unwrap()
        {
            std::thread::sleep(slow);
        }
        let reply = self.kept.serve(request);
        self.active.fetch_sub(1, AtomicOrdering::SeqCst);
        reply
    }
}

fn probe_session(probe: Arc<Probe>) -> (TempDir, Wasiverse, Arc<Session>) {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let session = Arc::new(
        wv.open_session(
            "scribe",
            SessionOptions {
                mounts: vec![Mount {
                    sandbox_path: "/work".to_string(),
                    writable: true,
                    source: MountSource::Provider(probe),
                }],
                ..SessionOptions::default()
            },
        )
        .unwrap(),
    );
    (store, wv, session)
}

/// Step a turn of `code` by hand, answering each file event from `probe`, until one whose
/// method is `park`, which is handed back unanswered.
fn step_until_parked(session: &Session, probe: &Probe, code: &str, park: &str) -> FsRequest {
    session.start(code, TurnOptions::default()).unwrap();
    loop {
        match session.step().unwrap() {
            Next::Event(Event::File { request, .. }) if request.method_name() == park => {
                return request;
            }
            Next::Event(Event::File { request, .. }) => {
                session.answer(Answer::File(probe.serve(request))).unwrap();
            }
            Next::Event(_) => {}
            Next::Done(_) => panic!("the turn ended before it asked for {park}"),
        }
    }
}

/// Step the turn on, answering each file event from `probe`, until it ends. Gives the error
/// that ended it, if one did.
fn step_to_end(session: &Session, probe: &Probe) -> Option<String> {
    loop {
        match session.step() {
            Ok(Next::Event(Event::File { request, .. })) => {
                session.answer(Answer::File(probe.serve(request))).unwrap();
            }
            Ok(Next::Event(_)) => {}
            Ok(Next::Done(_)) => return None,
            Err(e) => return Some(e.to_string()),
        }
    }
}

#[test]
fn a_close_of_a_turn_parked_on_its_caller_ends_it_at_the_callers_answer() {
    // The caller holds the turn's file event. A close only records itself: the caller's answer
    // is used, and the turn ends on the caller's thread, with each file call after it served by
    // the caller. So a program that had ended itself hands its writes over, and one still
    // running is stopped.
    let rows: [(&str, &str, &[&str], &str, &str); 6] = [
        ("z", "write", &["close keeps=false"], "closed", "skipped"),
        (
            "n",
            "sync",
            &["sync", "close keeps=true"],
            "closed",
            "finished",
        ),
        (
            "q",
            "sync",
            &["sync", "close keeps=true"],
            "quit",
            "finished",
        ),
        (
            "s",
            "sync",
            &["sync", "close keeps=true"],
            "quit",
            "finished",
        ),
        ("x", "close", &["close keeps=true"], "exit", "skipped"),
        ("t", "close", &["close keeps=false"], "closed", "skipped"),
    ];
    for (code, park, log, reason, outcome) in rows {
        let probe = Arc::new(Probe::default());
        let (_store, _wv, session) = probe_session(probe.clone());
        let parked = step_until_parked(&session, &probe, code, park);
        session.close();
        assert_eq!(session.ended_reason(), None, "{code}");
        session.answer(Answer::File(probe.serve(parked))).unwrap();
        step_to_end(&session, &probe);
        assert_eq!(*probe.kept.0.lock().unwrap(), log, "{code}");
        assert_eq!(
            session.ended_reason().as_ref().map(SessionEnd::as_str),
            Some(reason),
            "{code}"
        );
        assert_eq!(
            session
                .shutdown_outcome()
                .as_ref()
                .map(ShutdownOutcome::as_str),
            Some(outcome),
            "{code}"
        );
        let me = std::thread::current().id();
        assert!(
            probe.threads.lock().unwrap().iter().all(|t| *t == me),
            "{code}"
        );
    }
}

#[test]
fn a_close_while_the_caller_serves_a_parked_write_leaves_the_mount_to_the_caller() {
    // Another thread closes while this one is inside the provider for the parked write. The
    // provider is never called from two threads at once, nor from the closing thread, and the
    // answer this thread gives is used.
    let probe = Arc::new(Probe::default());
    *probe.slow_write.lock().unwrap() = Some(Duration::from_millis(600));
    let (_store, _wv, session) = probe_session(probe.clone());
    let parked = step_until_parked(&session, &probe, "z", "write");
    let closer = Arc::clone(&session);
    let closing = std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(150));
        let at = Instant::now();
        closer.close();
        at.elapsed()
    });
    let answered = session.answer(Answer::File(probe.serve(parked)));
    let took = closing.join().unwrap();
    assert!(answered.is_ok(), "{answered:?}");
    assert!(
        took < Duration::from_millis(300),
        "the close waited {took:?}"
    );
    let ended = step_to_end(&session, &probe);
    assert!(ended.is_some_and(|e| e.contains("closed")));
    assert_eq!(probe.most.load(AtomicOrdering::SeqCst), 1);
    let me = std::thread::current().id();
    assert!(probe.threads.lock().unwrap().iter().all(|t| *t == me));
    assert_eq!(*probe.kept.0.lock().unwrap(), ["close keeps=false"]);
    assert_eq!(session.ended_reason(), Some(SessionEnd::Closed));
}

#[test]
fn a_session_dropped_with_its_turn_parked_on_a_file_event_closes_the_turns_files() {
    // The caller holds the turn's file event and lets the session go without answering it,
    // whether or not it asked for a close first. No caller is left to end the turn, so the drop
    // ends it, and the mount gets its close for the file the turn holds open.
    for close_first in [false, true] {
        let probe = Arc::new(Probe::default());
        let (_store, _wv, session) = probe_session(probe.clone());
        let _parked = step_until_parked(&session, &probe, "n", "sync");
        if close_first {
            session.close();
        }
        drop(session);
        let log = probe.kept.0.lock().unwrap().clone();
        assert!(
            log.last().is_some_and(|l| l.starts_with("close")),
            "{close_first}: {log:?}"
        );
    }
}

/// A session of the scribe program over `probe`, that may live `lifetime`.
fn probe_session_living(probe: Arc<Probe>, lifetime: Duration) -> (TempDir, Wasiverse, Session) {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let session = wv
        .open_session(
            "scribe",
            SessionOptions {
                mounts: vec![Mount {
                    sandbox_path: "/work".to_string(),
                    writable: true,
                    source: MountSource::Provider(probe),
                }],
                lifetime: Some(lifetime),
                ..SessionOptions::default()
            },
        )
        .unwrap();
    (store, wv, session)
}

#[test]
fn a_turn_whose_caller_abandons_its_file_event_ends_with_the_session_at_once() {
    // The caller gives up the event it holds, whether or not a close was asked for first. The
    // turn ends here, on this thread, and the session with it. The abandoned call is answered
    // cancelled without reaching the mount. A program still running is stopped, so its writes
    // are thrown away. What a program that had finished still hands over is served here, as at
    // a close after the turn, and an exit ends the session as the exit does.
    let rows: [(&str, &str, &[&str], &str); 4] = [
        ("z", "write", &["close keeps=false"], "closed"),
        ("n", "sync", &["close keeps=true"], "closed"),
        ("q", "sync", &["close keeps=true"], "quit"),
        ("x", "close", &[], "exit"),
    ];
    for close_first in [false, true] {
        for (code, park, log, reason) in rows {
            let probe = Arc::new(Probe::default());
            let (_store, _wv, session) = probe_session(probe.clone());
            let _parked = step_until_parked(&session, &probe, code, park);
            let calls = probe.threads.lock().unwrap().len();
            if close_first {
                session.close();
                assert_eq!(session.ended_reason(), None, "{code}");
            }
            session.abandon();
            assert_eq!(
                session.ended_reason().as_ref().map(SessionEnd::as_str),
                Some(reason),
                "{code}"
            );
            assert_eq!(*probe.kept.0.lock().unwrap(), log, "{code} {close_first}");
            let me = std::thread::current().id();
            assert!(
                probe.threads.lock().unwrap()[calls..]
                    .iter()
                    .all(|t| *t == me)
            );
            session.close();
            assert!(
                session.start("n", TurnOptions::default()).is_err(),
                "{code}"
            );
        }
    }
}

#[test]
fn a_lifetime_that_passes_while_the_caller_serves_the_hand_over_keeps_what_was_handed_over() {
    // The program had finished its turn and met no stop, so the lifetime ends the session at
    // the caller's next step, and what the caller served of the hand-over is kept.
    let probe = Arc::new(Probe::default());
    let (_store, _wv, session) = probe_session_living(probe.clone(), Duration::from_millis(1500));
    let parked = step_until_parked(&session, &probe, "n", "sync");
    std::thread::sleep(Duration::from_millis(1800));
    session.answer(Answer::File(probe.serve(parked))).unwrap();
    step_to_end(&session, &probe);
    assert_eq!(session.ended_reason(), Some(SessionEnd::Lifetime));
    assert_eq!(*probe.kept.0.lock().unwrap(), ["sync"]);
}
