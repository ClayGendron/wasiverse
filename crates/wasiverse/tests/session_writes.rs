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

/// A session program whose turn opens `/work/a.txt` and writes "A" to it, then opens
/// `/work/b.txt` and writes "B" to it, and ends as the turn's first byte says: `n` returns
/// with both files open, `x` calls `proc_exit(3)`, and `q` quits.
fn duet() -> Vec<u8> {
    wat::parse_str(
        r#"(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_get" (func $prestat_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_dir_name"
    (func $prestat_name (param i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
  (memory (export "memory") 1)
  (global $heap (mut i32) (i32.const 4096))
  (data (i32.const 64) "a.txt")
  (data (i32.const 72) "b.txt")
  (data (i32.const 80) "A")
  (data (i32.const 88) "B")
  (func (export "_initialize"))
  (func (export "host_alloc") (param $len i32) (result i32)
    (local $ptr i32)
    (local.set $ptr (global.get $heap))
    (global.set $heap (i32.add (local.get $ptr) (local.get $len)))
    (local.get $ptr))
  (func (export "checkpoint") (param $mode i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) (i32.const 0))
  (func $work (result i32)
    (local $fd i32)
    (local.set $fd (i32.const 3))
    (block $found
      (loop $next
        (if (i32.eqz (call $prestat_get (local.get $fd) (i32.const 200)))
          (then
            (if (i32.eq (i32.load (i32.const 204)) (i32.const 5))
              (then
                (drop (call $prestat_name (local.get $fd) (i32.const 220) (i32.const 5)))
                (br_if $found
                  (i32.and
                    (i32.eq (i32.load (i32.const 220)) (i32.const 0x726f772f))
                    (i32.eq (i32.load8_u (i32.const 224)) (i32.const 107))))))))
        (local.set $fd (i32.add (local.get $fd) (i32.const 1)))
        (br_if $next (i32.lt_u (local.get $fd) (i32.const 32)))
        (unreachable)))
    (local.get $fd))
  (func $put (param $name i32) (param $data i32)
    (local $fd i32)
    (drop (call $path_open (call $work) (i32.const 0) (local.get $name) (i32.const 5)
      (i32.const 9) (i64.const 66) (i64.const 0) (i32.const 0) (i32.const 24)))
    (local.set $fd (i32.load (i32.const 24)))
    (i32.store (i32.const 0) (local.get $data))
    (i32.store (i32.const 4) (i32.const 1))
    (drop (call $fd_write (local.get $fd) (i32.const 0) (i32.const 1) (i32.const 16))))
  (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
    (local $ch i32)
    (local.set $ch (i32.load8_u (local.get $ptr)))
    (call $put (i32.const 64) (i32.const 80))
    (call $put (i32.const 72) (i32.const 88))
    (if (i32.eq (local.get $ch) (i32.const 120)) (then (call $proc_exit (i32.const 3))))
    (if (i32.eq (local.get $ch) (i32.const 113)) (then (return (i32.const 263))))
    (i32.const 0)))"#,
    )
    .unwrap()
}

/// A mount that keeps each write and logs what reaches it: a sync, and each close with whether
/// it keeps the file's writes.
#[derive(Default)]
struct Kept(Mutex<Vec<String>>);

impl HandleFileProvider for Kept {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let mut log = self.0.lock().unwrap();
        match request {
            FsRequest::Open { .. } => Ok(FsReply::Opened(wasiverse::OpenedHandle::new(
                1,
                wasiverse::FileStat::regular(1, 0, 0),
            ))),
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
    front_door_of(store, &[("scribe", scribe()), ("duet", duet())])
}

/// A front door whose catalog holds `programs`, each a session program by its name.
fn front_door_of(store: &Path, programs: &[(&str, Vec<u8>)]) -> Wasiverse {
    let mut toml = r#"schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"
"#
    .to_string();
    for (name, wasm) in programs {
        toml.push_str(&format!(
            r#"
[[programs]]
name = "{name}"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "{name} 1.0"
tools = false
sessions = true
snapshots = false

[[programs.files]]
role = "reactor"
asset_name = "{name}.wasm"
local_path = "{name}/{name}.wasm"
size_bytes = {size}
sha256 = "{sha}"
"#,
            size = wasm.len(),
            sha = sha256_hex(wasm),
        ));
        let dir = store.join("v0.1.0").join(name);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(format!("{name}.wasm")), wasm).unwrap();
    }
    Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.to_path_buf());
        o.catalog = Some(wasiverse::Catalog::from_toml_str(&toml).unwrap());
        o.cache = Cache::Off;
        o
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
        .open_session("scribe", {
            let mut o = SessionOptions::default();
            o.mounts = vec![Mount::writable(
                MountSource::Provider(kept.clone()),
                "/work",
            )];
            o
        })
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
    let mut fuel = TurnOptions::default();
    fuel.max_fuel = Some(Some(2_000_000));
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
        wv.open_session("scribe", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(
                MountSource::Provider(Arc::new(Watched {
                    kept: kept.clone(),
                    wrote: Mutex::new(Some(wrote)),
                })),
                "/work",
            )];
            opts
        })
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
    let mut cancelled = TurnOptions::default();
    cancelled.cancel = Some(cancel);
    let mut no_fuel = TurnOptions::default();
    no_fuel.max_fuel = Some(Some(0));
    for (opts, stop, fuel) in [
        (cancelled, StopReason::Cancelled, None),
        (no_fuel, StopReason::OutOfFuel, Some(0)),
    ] {
        let store = TempDir::new().unwrap();
        let wv = front_door(store.path());
        let kept = Arc::new(Kept::default());
        let session = wv
            .open_session("scribe", {
                let mut opts = SessionOptions::default();
                opts.mounts = vec![Mount::writable(
                    MountSource::Provider(kept.clone()),
                    "/work",
                )];
                opts
            })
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
            matches!(&next, Err(wasiverse::Error::SessionEnded { reason, .. }) if *reason == stop.to_string()),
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
        .open_session("scribe", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(
                MountSource::Provider(kept.clone()),
                "/work",
            )];
            opts
        })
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
        wv.open_session("scribe", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(MountSource::Provider(probe), "/work")];
            opts
        })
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
    // gives the event up, as an abandon does: the mount gets a close for the file the turn
    // holds open, and the close keeps none of the writes the mount was not yet given.
    for close_first in [false, true] {
        let probe = Arc::new(Probe::default());
        let (_store, _wv, session) = probe_session(probe.clone());
        let _parked = step_until_parked(&session, &probe, "n", "sync");
        if close_first {
            session.close();
        }
        drop(session);
        let log = probe.kept.0.lock().unwrap().clone();
        assert_eq!(log, ["close keeps=false"], "{close_first}");
    }
}

/// A session of the scribe program over `probe`, that may live `lifetime`.
fn probe_session_living(probe: Arc<Probe>, lifetime: Duration) -> (TempDir, Wasiverse, Session) {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let session = wv
        .open_session("scribe", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(MountSource::Provider(probe), "/work")];
            opts.lifetime = Some(lifetime);
            opts
        })
        .unwrap();
    (store, wv, session)
}

#[test]
fn a_turn_whose_caller_abandons_its_file_event_ends_with_the_session_at_once() {
    // The caller gives up the event it holds, whether or not a close was asked for first. The
    // turn ends here, on this thread, and the session with it. The abandoned call is answered
    // cancelled, and the file it was for is closed without its writes, so a close that would
    // have kept them is sent again to keep none, and so is one a stop made. A program still
    // running is stopped. One that had finished hands nothing more over, and its shutdown is
    // skipped. An exit or a quit ends the session as it does.
    let rows: [(&str, &str, &[&str], &str); 5] = [
        ("z", "write", &["close keeps=false"], "closed"),
        ("n", "sync", &["close keeps=false"], "closed"),
        ("q", "sync", &["close keeps=false"], "quit"),
        ("x", "close", &["close keeps=false"], "exit"),
        ("t", "close", &["close keeps=false"], "closed"),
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
            assert_eq!(session.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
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

/// A mount that serves `a.txt` as handle 1 and `b.txt` as handle 2, and logs, with its thread,
/// each write, sync, and close that reaches it by the file's name. It panics at the call
/// `panic_at` names, once that call is logged, and with `poison` at every call after that too.
#[derive(Default)]
struct Ledger {
    log: Mutex<Vec<(String, std::thread::ThreadId)>>,
    panic_at: Option<&'static str>,
    poison: bool,
    panicked: std::sync::atomic::AtomicBool,
}

impl Ledger {
    fn name(handle: u64) -> &'static str {
        if handle == 1 { "a" } else { "b" }
    }

    /// The method and the file name of `request`, as the log gives them.
    fn call(request: &FsRequest) -> String {
        match request {
            FsRequest::Write { handle, .. } => format!("write {}", Self::name(*handle)),
            FsRequest::Sync { handle, .. } => format!("sync {}", Self::name(*handle)),
            FsRequest::Close { handle, .. } => format!("close {}", Self::name(*handle)),
            other => other.method_name().to_string(),
        }
    }

    fn entries(&self) -> Vec<String> {
        self.log
            .lock()
            .unwrap()
            .iter()
            .map(|e| e.0.clone())
            .collect()
    }
}

impl HandleFileProvider for Ledger {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let entry = match &request {
            FsRequest::Close { commit, .. } => {
                Some(format!("{} keeps={commit}", Self::call(&request)))
            }
            FsRequest::Write { .. } | FsRequest::Sync { .. } => Some(Self::call(&request)),
            _ => None,
        };
        if let Some(entry) = entry {
            let me = std::thread::current().id();
            self.log.lock().unwrap().push((entry, me));
        }
        let again = self.poison && self.panicked.load(AtomicOrdering::SeqCst);
        if again || self.panic_at.is_some_and(|at| at == Self::call(&request)) {
            self.panicked.store(true, AtomicOrdering::SeqCst);
            panic!("a mount that panics at {}", Self::call(&request));
        }
        match request {
            FsRequest::Open { path, .. } => {
                let handle = if path.ends_with("a.txt") { 1 } else { 2 };
                Ok(FsReply::Opened(wasiverse::OpenedHandle::new(
                    handle,
                    wasiverse::FileStat::regular(handle, 0, 0),
                )))
            }
            FsRequest::StatHandle { handle, .. } => {
                Ok(FsReply::Stat(wasiverse::FileStat::regular(handle, 0, 0)))
            }
            FsRequest::Write { data, .. } => Ok(FsReply::Written(data.len() as u64)),
            FsRequest::Sync { .. } | FsRequest::Close { .. } => Ok(FsReply::Unit),
            _ => Err(FsError::errno(Errno::NoSys)),
        }
    }
}

/// How the caller lets go of a turn whose file event it holds.
#[derive(Clone, Copy, Debug)]
enum LetGo {
    Abandon,
    Drop,
}

#[test]
fn an_abandon_keeps_what_was_handed_over_and_closes_the_rest_without_their_writes() {
    // The turn holds two files, `a` and `b`. The caller gives up the turn's file event for the
    // call named, by an abandon or by a drop. What the caller answered before is kept. The file
    // whose call it gave up, and each file not yet reached, is closed with no commit, on this
    // thread, and nothing more is written or synced. A close that would have committed is sent
    // again to commit nothing. The shutdown is skipped, and an exit or a quit ends the session
    // as it does.
    let rows: [(&str, &str, &[&str], SessionEnd); 7] = [
        ("n", "write a", &["close a keeps=false"], SessionEnd::Closed),
        (
            "n",
            "write b",
            &["close a keeps=false", "close b keeps=false"],
            SessionEnd::Closed,
        ),
        (
            "n",
            "sync a",
            &["close a keeps=false", "close b keeps=false"],
            SessionEnd::Closed,
        ),
        (
            "n",
            "sync b",
            &["close a keeps=false", "close b keeps=false"],
            SessionEnd::Closed,
        ),
        (
            "q",
            "sync a",
            &["close a keeps=false", "close b keeps=false"],
            SessionEnd::Quit,
        ),
        (
            "x",
            "close a",
            &["close a keeps=false", "close b keeps=false"],
            SessionEnd::Exit,
        ),
        ("x", "close b", &["close b keeps=false"], SessionEnd::Exit),
    ];
    for how in [LetGo::Abandon, LetGo::Drop] {
        for (code, park, after, reason) in rows.clone() {
            let ledger = Arc::new(Ledger::default());
            let store = TempDir::new().unwrap();
            let wv = front_door(store.path());
            let session = wv
                .open_session("duet", {
                    let mut opts = SessionOptions::default();
                    opts.mounts = vec![Mount::writable(
                        MountSource::Provider(ledger.clone()),
                        "/work",
                    )];
                    opts
                })
                .unwrap();
            session.start(code, TurnOptions::default()).unwrap();
            loop {
                match session.step().unwrap() {
                    Next::Event(Event::File { request, .. }) if Ledger::call(&request) == park => {
                        break;
                    }
                    Next::Event(Event::File { request, .. }) => {
                        session.answer(Answer::File(ledger.serve(request))).unwrap();
                    }
                    Next::Event(_) => {}
                    Next::Done(_) => panic!("{code}: the turn ended before {park}"),
                }
            }
            let before = ledger.log.lock().unwrap().len();
            let at = format!("{how:?} {code} at {park}");
            match how {
                LetGo::Abandon => {
                    session.abandon();
                    assert_eq!(session.ended_reason(), Some(reason), "{at}");
                    assert_eq!(
                        session.shutdown_outcome(),
                        Some(ShutdownOutcome::Skipped),
                        "{at}"
                    );
                }
                LetGo::Drop => drop(session),
            }
            assert_eq!(ledger.entries()[before..], *after, "{at}");
            let me = std::thread::current().id();
            assert!(
                ledger.log.lock().unwrap()[before..]
                    .iter()
                    .all(|e| e.1 == me),
                "{at}"
            );
        }
    }
}

#[test]
fn a_mount_that_panics_ends_the_session_and_is_called_no_more() {
    // A panic in the caller's mount unwinds through the turn to the caller, and the turn's open
    // files go with it. No file is closed: a close would call the mount that panicked again,
    // and a second panic while the first unwinds would end the process. The session ends
    // `error`, its shutdown skipped.
    for at in ["write a", "write b", "sync a", "sync b"] {
        let ledger = Arc::new(Ledger {
            panic_at: Some(at),
            ..Ledger::default()
        });
        let store = TempDir::new().unwrap();
        let wv = front_door(store.path());
        let session = wv
            .open_session("duet", {
                let mut opts = SessionOptions::default();
                opts.mounts = vec![Mount::writable(
                    MountSource::Provider(ledger.clone()),
                    "/work",
                )];
                opts
            })
            .unwrap();
        let ran = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            session.run("n", TurnOptions::default())
        }));
        assert!(ran.is_err(), "{at}: the panic reached the caller");
        let log = ledger.entries();
        assert_eq!(log.last().map(String::as_str), Some(at), "{at}: {log:?}");
        assert!(!log.iter().any(|e| e.starts_with("close")), "{at}: {log:?}");
        assert_eq!(
            session.ended_reason().as_ref().map(SessionEnd::as_str),
            Some("error"),
            "{at}"
        );
        assert_eq!(
            session.shutdown_outcome(),
            Some(ShutdownOutcome::Skipped),
            "{at}"
        );
        drop(session);
        assert!(
            !ledger.entries().iter().any(|e| e.starts_with("close")),
            "{at}"
        );
    }
}

#[test]
fn a_session_dropped_while_its_caller_panics_calls_no_mount() {
    // A caller that steps by hand serves its mount itself, so a panic there unwinds through the
    // caller and drops the session. The drop calls no mount, the one that panicked above all:
    // a second panic while the first unwinds would end the process. With `poison`, the mount
    // panics at every call after its first panic, as one whose lock the panic poisoned does.
    for poison in [false, true] {
        let ledger = Arc::new(Ledger {
            panic_at: Some("sync a"),
            poison,
            ..Ledger::default()
        });
        let store = TempDir::new().unwrap();
        let ran = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let wv = front_door(store.path());
            let session = wv
                .open_session("duet", {
                    let mut opts = SessionOptions::default();
                    opts.mounts = vec![Mount::writable(
                        MountSource::Provider(ledger.clone()),
                        "/work",
                    )];
                    opts
                })
                .unwrap();
            session.start("n", TurnOptions::default()).unwrap();
            loop {
                match session.step().unwrap() {
                    Next::Event(Event::File { request, .. }) => {
                        session.answer(Answer::File(ledger.serve(request))).unwrap();
                    }
                    Next::Event(_) => {}
                    Next::Done(_) => break,
                }
            }
        }));
        assert!(
            ran.is_err(),
            "poison={poison}: the panic reached the caller"
        );
        assert_eq!(
            ledger.entries(),
            ["write a", "write b", "sync a"],
            "poison={poison}"
        );
    }
}

#[test]
fn a_mount_that_panics_in_the_callers_own_loop_is_called_no_more() {
    // A caller that steps by hand serves its mount itself, and the mount panics at the sync of
    // `a`. The caller catches the panic outside its loop, so the panic left the event it held,
    // and keeps the session. The mount is called no more: the turn's later calls to it, a later
    // turn's, and the drop's closes each fail without reaching it, and the turn's record names
    // the first such call as a fault.
    let ledger = Arc::new(Ledger {
        panic_at: Some("sync a"),
        ..Ledger::default()
    });
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let session = wv
        .open_session("duet", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(
                MountSource::Provider(ledger.clone()),
                "/work",
            )];
            opts
        })
        .unwrap();
    session.start("n", TurnOptions::default()).unwrap();
    let caught = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        loop {
            match session.step().unwrap() {
                Next::Event(Event::File { request, .. }) => {
                    session.answer(Answer::File(ledger.serve(request))).unwrap();
                }
                Next::Event(_) => {}
                Next::Done(_) => break,
            }
        }
    }));
    assert!(caught.is_err(), "the panic reached the caller");
    let seen = ["write a", "write b", "sync a"];
    assert_eq!(ledger.entries(), seen);
    // The caller answers the call it left, and steps the turn to its end.
    session
        .answer(Answer::File(Err(FsError::errno(Errno::Io))))
        .unwrap();
    let done = loop {
        match session.step().unwrap() {
            Next::Event(Event::File { request, .. }) => {
                session.answer(Answer::File(ledger.serve(request))).unwrap();
            }
            Next::Event(_) => {}
            Next::Done(done) => break done,
        }
    };
    assert_eq!(ledger.entries(), seen);
    let faults: Vec<_> = done.files.faults.iter().map(|f| &f.method).collect();
    assert_eq!(faults, ["sync"], "{:?}", done.files.faults);
    assert!(
        done.files.faults[0].error.contains("panicked"),
        "{:?}",
        done.files.faults
    );
    session.run("n", TurnOptions::default()).unwrap();
    assert_eq!(ledger.entries(), seen);
    drop(session);
    assert_eq!(ledger.entries(), seen);
}

#[test]
fn an_abandon_whose_close_panics_calls_that_mount_no_more_and_returns() {
    // The caller gives up `a`'s write while the program runs. The stop closes `a` with no
    // commit, and the mount panics there. The panic is caught at that call, the mount is called
    // no more, so `b` is never closed by it, and the abandon returns with the session ended as
    // an abandon ends it.
    let ledger = Arc::new(Ledger {
        panic_at: Some("close a"),
        ..Ledger::default()
    });
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let session = wv
        .open_session("duet", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(
                MountSource::Provider(ledger.clone()),
                "/work",
            )];
            opts
        })
        .unwrap();
    session.start("n", TurnOptions::default()).unwrap();
    loop {
        match session.step().unwrap() {
            Next::Event(Event::File { request, .. }) if Ledger::call(&request) == "write a" => {
                break;
            }
            Next::Event(Event::File { request, .. }) => {
                session.answer(Answer::File(ledger.serve(request))).unwrap();
            }
            Next::Event(_) => {}
            Next::Done(_) => panic!("the turn ended before write a"),
        }
    }
    let abandoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| session.abandon()));
    assert!(abandoned.is_ok(), "the abandon returned");
    assert_eq!(ledger.entries(), ["close a keeps=false"]);
    assert_eq!(session.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(session.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
}

#[test]
fn a_caller_that_leaves_once_its_turn_has_ended_ends_the_session_with_no_shutdown() {
    // A binding steps a turn for a caller, and the caller leaves, by a cancel or an interrupt,
    // in the step that ends the turn: the turn handed its file over, and the caller never took
    // its result. The session ends `closed` with the shutdown skipped, and the file still open
    // is closed with no commit, since a shutdown would write after the caller left.
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let kept = Arc::new(Kept::default());
    let session = wv
        .open_session("scribe", {
            let mut o = SessionOptions::default();
            o.mounts = vec![Mount::writable(
                MountSource::Provider(kept.clone()),
                "/work",
            )];
            o
        })
        .unwrap();
    session.run("n", TurnOptions::default()).unwrap();
    assert_eq!(*kept.0.lock().unwrap(), ["sync"]);
    wasiverse::internal::leave(&session);
    assert_eq!(*kept.0.lock().unwrap(), ["sync", "close keeps=false"]);
    assert_eq!(session.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(session.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
}

/// A mount that serves as `inner` does, and trips `cancel` once it has answered the call `at`
/// names, as a caller's code that cancels from inside its own mount does.
struct Trips {
    inner: Arc<Ledger>,
    at: &'static str,
    cancel: CancelHandle,
}

impl HandleFileProvider for Trips {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let call = Ledger::call(&request);
        let answer = self.inner.serve(request);
        if call == self.at {
            self.cancel.cancel();
        }
        answer
    }
}

#[test]
fn a_cancel_during_a_turns_hand_over_ends_the_turn_and_the_session_cancelled() {
    // The turn holds two files, `a` and `b`, and the caller's mount cancels the turn from inside
    // the hand-over's call for `a`. What the mount answered stays answered. Nothing more is
    // synced or committed: each file still open is closed with no commit. The turn is stopped
    // `cancelled`, and the session ends with it, its shutdown skipped, whatever ending the
    // program had made.
    let rows: [(&str, &str, &[&str]); 3] = [
        (
            "n",
            "sync a",
            &["close a keeps=false", "close b keeps=false"],
        ),
        (
            "q",
            "sync a",
            &["close a keeps=false", "close b keeps=false"],
        ),
        ("x", "close a", &["close b keeps=false"]),
    ];
    for (code, at, after) in rows {
        let ledger = Arc::new(Ledger::default());
        let cancel = CancelHandle::new();
        let trips = Arc::new(Trips {
            inner: ledger.clone(),
            at,
            cancel: cancel.clone(),
        });
        let store = TempDir::new().unwrap();
        let wv = front_door(store.path());
        let session = wv
            .open_session("duet", {
                let mut opts = SessionOptions::default();
                opts.mounts = vec![Mount::writable(MountSource::Provider(trips), "/work")];
                opts
            })
            .unwrap();
        let mut opts = TurnOptions::default();
        opts.cancel = Some(cancel);
        let done = session.run(code, opts).unwrap();
        let entries = ledger.entries();
        let tripped = entries.iter().position(|e| e.starts_with(at)).unwrap();
        let row = format!("{code} at {at}: {entries:?}");
        assert_eq!(entries[tripped + 1..], *after, "{row}");
        assert_eq!(done.stopped, Some(StopReason::Cancelled), "{row}");
        assert_eq!(
            session.ended_reason(),
            Some(SessionEnd::Stopped(StopReason::Cancelled)),
            "{row}"
        );
        assert_eq!(
            session.shutdown_outcome(),
            Some(ShutdownOutcome::Skipped),
            "{row}"
        );
    }
}

#[test]
fn a_cancel_during_a_quits_shutdown_ends_the_turn_and_the_session_cancelled() {
    // The program quits, so its shutdown runs before the turn's result is made, and the
    // caller's mount cancels the turn from inside the shutdown's committing close of `a`. What
    // the mount answered stays answered, `b` is closed with no commit, the turn is stopped
    // `cancelled`, and so is the session, its shutdown cut short.
    let ledger = Arc::new(Ledger::default());
    let cancel = CancelHandle::new();
    let trips = Arc::new(Trips {
        inner: ledger.clone(),
        at: "close a",
        cancel: cancel.clone(),
    });
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let session = wv
        .open_session("duet", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(MountSource::Provider(trips), "/work")];
            opts
        })
        .unwrap();
    let mut opts = TurnOptions::default();
    opts.cancel = Some(cancel);
    let done = session.run("q", opts).unwrap();
    assert_eq!(
        ledger.entries(),
        [
            "write a",
            "write b",
            "sync a",
            "sync b",
            "close a keeps=true",
            "close b keeps=false"
        ]
    );
    assert_eq!(done.stopped, Some(StopReason::Cancelled));
    assert_eq!(
        session.ended_reason(),
        Some(SessionEnd::Stopped(StopReason::Cancelled))
    );
    assert_eq!(session.shutdown_outcome(), Some(ShutdownOutcome::Stopped));
    session.close();
    assert_eq!(ledger.entries().len(), 6);
}

#[test]
fn an_abandon_of_a_finished_turn_whose_close_panics_ends_with_its_shutdown_skipped() {
    // The turn has ended and hands its files over. The caller gives up the sync of `a`, so the
    // program's shutdown is not to run, and the mount panics as `a` is closed with no commit.
    // The panic leaves the abandon, the mount is called no more, and the session still ends
    // as an abandon ends it, its shutdown skipped. Dropping it then calls the mount no more.
    let ledger = Arc::new(Ledger {
        panic_at: Some("close a"),
        poison: true,
        ..Ledger::default()
    });
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let session = wv
        .open_session("duet", {
            let mut opts = SessionOptions::default();
            opts.mounts = vec![Mount::writable(
                MountSource::Provider(ledger.clone()),
                "/work",
            )];
            opts
        })
        .unwrap();
    session.start("n", TurnOptions::default()).unwrap();
    loop {
        match session.step().unwrap() {
            Next::Event(Event::File { request, .. }) if Ledger::call(&request) == "sync a" => {
                break;
            }
            Next::Event(Event::File { request, .. }) => {
                session.answer(Answer::File(ledger.serve(request))).unwrap();
            }
            Next::Event(_) => {}
            Next::Done(_) => panic!("the turn ended before sync a"),
        }
    }
    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| session.abandon()));
    assert_eq!(
        ledger.entries(),
        ["write a", "write b", "close a keeps=false"]
    );
    assert_eq!(session.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(session.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
    drop(session);
    assert_eq!(
        ledger.entries(),
        ["write a", "write b", "close a keeps=false"]
    );
}
