#![forbid(unsafe_code)]
//! What each way a session ends does with a file its program still holds open on a mount the
//! caller serves: whether the file's writes are handed over or thrown away, and whether the
//! mount is called at all.

use std::cell::RefCell;
use std::time::{Duration, Instant};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::session::{
    Closing, Expired, SessionEnd, SessionMachine, ShutdownOutcome, TurnConfig, TurnStep,
    TurnStepFinished,
};
use wasiverse_core::step::{HostReply, HostRequest};
use wasiverse_core::wasi_p1::{
    Errno, FileStat, FsError, FsReply, FsRequest, MountBackend, MountSpec, OpenedHandle,
};

/// The session program the front door's checks share. Its turn opens `/work/out.txt`, writes
/// "saved", and then ends as the turn's first byte says: `n` returns, `x` calls
/// `proc_exit(3)`, `q` quits, `s` quits with a shutdown that calls `proc_exit(0)`, `t` traps,
/// and any other byte spins.
fn scribe() -> Vec<u8> {
    wat::parse_str(scribe_text()).unwrap()
}

fn scribe_text() -> String {
    let path = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../wasiverse-node/test/fixtures/session_scribe.wat");
    std::fs::read_to_string(path).unwrap()
}

/// A served mount that logs what reaches the program's file: each sync, and each close with
/// whether it keeps the file's writes.
#[derive(Default)]
struct Kept {
    log: Vec<String>,
}

const FILE: u64 = 1;
const FOLDER: u64 = 100;

impl Kept {
    fn answer(&mut self, seq: u64, request: HostRequest) -> HostReply {
        let HostRequest::Fs(fs_req) = request else {
            return HostReply::Slept { seq };
        };
        let result = match fs_req {
            FsRequest::Open { folder_only, .. } => Ok(FsReply::Opened(if folder_only {
                OpenedHandle {
                    handle: FOLDER,
                    stat: FileStat::directory(2, 0),
                }
            } else {
                OpenedHandle {
                    handle: FILE,
                    stat: FileStat::regular(1, 0, 0),
                }
            })),
            FsRequest::StatHandle { handle, .. } if handle == FOLDER => {
                Ok(FsReply::Stat(FileStat::directory(2, 0)))
            }
            FsRequest::StatHandle { .. } => Ok(FsReply::Stat(FileStat::regular(1, 0, 0))),
            FsRequest::Write { data, .. } => Ok(FsReply::Written(data.len() as u64)),
            FsRequest::Sync { .. } => {
                self.log.push("sync".to_string());
                Ok(FsReply::Unit)
            }
            FsRequest::Close { handle, commit, .. } => {
                if handle == FILE {
                    self.log.push(format!("close keeps={commit}"));
                }
                Ok(FsReply::Unit)
            }
            _ => Err(FsError::errno(Errno::NoSys)),
        };
        HostReply::Fs { seq, result }
    }
}

fn sandbox(ticker: EpochTicker) -> SandboxEngine {
    SandboxEngine::with_ticker(
        PoolConfig::single_slot(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        ticker,
    )
    .unwrap()
}

/// A scribe session over a `Kept` mount at `/work`, with `config` for the rest.
fn open(sandbox: &SandboxEngine, kept: &RefCell<Kept>, config: SessionConfig) -> SessionMachine {
    open_program(&scribe(), sandbox, kept, config)
}

fn open_program(
    wasm: &[u8],
    sandbox: &SandboxEngine,
    kept: &RefCell<Kept>,
    config: SessionConfig,
) -> SessionMachine {
    let (module, _) = sandbox.load_or_compile_wasm(wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, false).unwrap();
    sandbox
        .open_session(
            pre,
            SessionConfig {
                mounts: vec![MountSpec::new(
                    "/work".to_string(),
                    true,
                    MountBackend::Host { mount_id: 7 },
                )],
                ..config
            },
            |seq, req| kept.borrow_mut().answer(seq, req),
        )
        .unwrap()
}

fn turn(code: &str) -> TurnConfig {
    TurnConfig {
        code: code.as_bytes().to_vec(),
        fuel_slice: 10_000,
        ..TurnConfig::default()
    }
}

/// Step a turn to its end, answering the mount from `kept`, or `None` when it failed.
fn step_to_end(
    m: &mut SessionMachine,
    code: &str,
    kept: &RefCell<Kept>,
    close_first: bool,
) -> Option<TurnStepFinished> {
    let mut stepper = m.start_turn_step(turn(code)).unwrap();
    if close_first {
        assert!(matches!(m.begin_close(), Closing::Recorded));
    }
    let mut reply = None;
    loop {
        match stepper.step(reply.take()) {
            Ok(TurnStep::Done(finished)) => return Some(finished),
            Ok(TurnStep::NeedsHost { seq, request, .. }) => {
                reply = Some(kept.borrow_mut().answer(seq, request));
            }
            Ok(TurnStep::Yielded) => {}
            Err(_) => return None,
        }
    }
}

/// Run what a close hands back, or a quit's shutdown, answering the mount from `kept`.
fn run_shutdown(
    m: &mut SessionMachine,
    work: Option<wasiverse_core::session::ShutdownWork>,
    kept: &RefCell<Kept>,
) {
    if let Some(work) = work {
        let done = work.run(&mut |seq, req| kept.borrow_mut().answer(seq, req));
        m.end_shutdown(done);
    }
}

/// When the close lands in a turn of `code`: before the program runs, once it has run to its
/// end but before the session takes the turn back, or after.
#[derive(Clone, Copy, Debug)]
enum CloseLands {
    BeforeTheProgramRuns,
    AsTheTurnFinishes,
    AfterTheTurn,
}

/// What reached the mount, and how the session ended, for a close that lands as `when` says.
fn close_landing(code: &str, when: CloseLands) -> (Vec<String>, String, ShutdownOutcome) {
    let sandbox = sandbox(EpochTicker::manual());
    let kept = RefCell::new(Kept::default());
    let mut m = open(
        &sandbox,
        &kept,
        SessionConfig {
            shutdown_timeout: Duration::from_secs(5),
            ..SessionConfig::default()
        },
    );
    let close_first = matches!(when, CloseLands::BeforeTheProgramRuns);
    let finished = step_to_end(&mut m, code, &kept, close_first);
    if matches!(when, CloseLands::AsTheTurnFinishes) {
        assert!(matches!(m.begin_close(), Closing::Recorded));
    }
    match finished {
        Some(finished) => {
            let shutdown = m.return_turn(finished).1;
            run_shutdown(&mut m, shutdown, &kept);
        }
        None => m.abort_in_flight_turn(SessionEnd::Closed),
    }
    if matches!(when, CloseLands::AfterTheTurn) {
        match m.begin_close() {
            Closing::Shutdown(work) => run_shutdown(&mut m, Some(work), &kept),
            Closing::Ended | Closing::Recorded => {}
        }
    }
    let ended = m.ended().unwrap().to_string();
    let outcome = m.shutdown_outcome().unwrap().clone();
    drop(m);
    (kept.into_inner().log, ended, outcome)
}

#[test]
fn a_close_that_lands_as_a_turn_finishes_ends_it_as_a_close_after_the_turn_does() {
    // A program that has run its turn to its end, or quit, has met no stop. A close that lands
    // before the session takes the turn back is answered as one that lands just after: the
    // program's shutdown runs, and the file's writes are handed over.
    for (code, ended) in [("n", "closed"), ("q", "quit")] {
        let after = close_landing(code, CloseLands::AfterTheTurn);
        let finishing = close_landing(code, CloseLands::AsTheTurnFinishes);
        assert_eq!(after, finishing, "{code}");
        assert_eq!(after.1, ended, "{code}");
        assert_eq!(after.2, ShutdownOutcome::Clean, "{code}");
        assert_eq!(
            after.0.last().map(String::as_str),
            Some("close keeps=true"),
            "{code}"
        );
    }
}

#[test]
fn a_close_that_lands_as_the_program_exits_ends_the_session_as_the_exit_does() {
    // The program exited before the close was seen, so it met no stop. Its exit ends the
    // session, and the writes its exit handed over are kept, as when the close comes after.
    let after = close_landing("x", CloseLands::AfterTheTurn);
    let finishing = close_landing("x", CloseLands::AsTheTurnFinishes);
    assert_eq!(after, finishing);
    assert_eq!(after.1, "exit");
    assert_eq!(after.0, ["close keeps=true"]);
}

#[test]
fn a_close_that_lands_while_the_program_runs_stops_the_turn() {
    // The close is a stop: the program's shutdown is skipped and nothing it wrote is kept.
    for code in ["n", "q", "z"] {
        let (log, ended, outcome) = close_landing(code, CloseLands::BeforeTheProgramRuns);
        assert_eq!(ended, "closed", "{code}");
        assert_eq!(outcome, ShutdownOutcome::Skipped, "{code}");
        assert!(
            !log.contains(&"close keeps=true".to_string()),
            "{code}: {log:?}"
        );
    }
}

#[test]
fn a_close_whose_shutdown_does_not_finish_throws_an_open_files_writes_away() {
    // A shutdown that traps, that has no time to run, or that the program does not have, never
    // reaches its end. The writes of the files still open are thrown away, as a stop's are,
    // and the mount is told so.
    let declared = r#"(func (export "shutdown") (result i32)"#;
    let shutdowns = [
        (
            "trap",
            format!("{declared} unreachable"),
            Duration::from_secs(5),
        ),
        (
            "none",
            r#"(func (result i32)"#.to_string(),
            Duration::from_secs(5),
        ),
        ("no time", declared.to_string(), Duration::ZERO),
    ];
    for (case, shutdown, shutdown_timeout) in shutdowns {
        let wasm = wat::parse_str(scribe_text().replacen(declared, &shutdown, 1)).unwrap();
        let sandbox = sandbox(EpochTicker::manual());
        let kept = RefCell::new(Kept::default());
        let mut m = open_program(
            &wasm,
            &sandbox,
            &kept,
            SessionConfig {
                shutdown_timeout,
                ..SessionConfig::default()
            },
        );
        m.run_turn(turn("n"), |seq, req| kept.borrow_mut().answer(seq, req))
            .unwrap();
        m.close_with_handler(&mut |seq, req| kept.borrow_mut().answer(seq, req));
        assert_eq!(m.ended(), Some(&SessionEnd::Closed), "{case}");
        assert_ne!(
            m.shutdown_outcome(),
            Some(&ShutdownOutcome::Clean),
            "{case}"
        );
        drop(m);
        assert_eq!(
            kept.into_inner().log,
            ["sync", "close keeps=false"],
            "{case}"
        );
    }
}

#[test]
fn a_quit_hands_the_turns_writes_over_before_its_shutdown_runs() {
    // The turn's own writes reach the mount in the turn, whatever the shutdown then does. A
    // shutdown that runs past its limit is stopped, and the close throws away only what came
    // after the turn. One that exits has finished, as one that returns has.
    let declared = r#"(func (export "shutdown") (result i32)"#;
    let hangs = format!("{declared} (loop $spin (br $spin))");
    let shutdowns = [
        ("q", declared.to_string(), "close keeps=true", true),
        ("s", declared.to_string(), "close keeps=true", true),
        ("q", hangs, "close keeps=false", false),
    ];
    for (code, shutdown, close, finished) in shutdowns {
        let wasm = wat::parse_str(scribe_text().replacen(declared, &shutdown, 1)).unwrap();
        let sandbox = sandbox(EpochTicker::new(Duration::from_millis(5)));
        let kept = RefCell::new(Kept::default());
        let mut m = open_program(
            &wasm,
            &sandbox,
            &kept,
            SessionConfig {
                shutdown_timeout: Duration::from_millis(200),
                ..SessionConfig::default()
            },
        );
        let done = m
            .run_turn(turn(code), |seq, req| kept.borrow_mut().answer(seq, req))
            .unwrap();
        assert_eq!(done.termination.exit_code(), Some(7), "{code}");
        assert!(done.file_record.refused.is_empty(), "{code}");
        assert_eq!(m.ended(), Some(&SessionEnd::Quit), "{code}");
        let outcome = m.shutdown_outcome().unwrap();
        assert_eq!(
            *outcome == ShutdownOutcome::Clean,
            finished,
            "{code}: {outcome:?}"
        );
        drop(m);
        assert_eq!(kept.into_inner().log, ["sync", close], "{code}");
    }
}

#[test]
fn a_close_of_an_open_session_runs_its_shutdown_and_hands_the_writes_over() {
    let sandbox = sandbox(EpochTicker::manual());
    let kept = RefCell::new(Kept::default());
    let mut m = open(&sandbox, &kept, SessionConfig::default());
    m.run_turn(turn("n"), |seq, req| kept.borrow_mut().answer(seq, req))
        .unwrap();
    m.close_with_handler(&mut |seq, req| kept.borrow_mut().answer(seq, req));
    assert_eq!(m.ended(), Some(&SessionEnd::Closed));
    assert_eq!(m.shutdown_outcome(), Some(&ShutdownOutcome::Clean));
    drop(m);
    assert_eq!(kept.into_inner().log, ["sync", "close keeps=true"]);
}

#[test]
fn an_ending_with_no_turn_running_calls_the_mount_no_more() {
    // The idle limit, a lifetime with no turn running, and a drop run none of the caller's
    // code. The writes of the turn before reached the mount at that turn's end, by a sync, and
    // the file is never closed.
    for ending in ["idle", "lifetime", "drop"] {
        let sandbox = sandbox(EpochTicker::manual());
        let kept = RefCell::new(Kept::default());
        let mut m = open(
            &sandbox,
            &kept,
            SessionConfig {
                lifetime: (ending == "lifetime").then(|| Duration::from_secs(3600)),
                ..SessionConfig::default()
            },
        );
        m.run_turn(turn("n"), |seq, req| kept.borrow_mut().answer(seq, req))
            .unwrap();
        if ending != "drop" {
            let later = Instant::now() + Duration::from_secs(1 << 20);
            let Expired::Ended(released) = m.expire_if_due(later) else {
                panic!("the session was not due");
            };
            drop(released);
            assert_eq!(m.ended().map(SessionEnd::as_str), Some(ending));
        }
        drop(m);
        assert_eq!(kept.into_inner().log, ["sync"], "{ending}");
    }
}

#[test]
fn a_lifetime_that_stops_a_running_turn_throws_its_open_files_writes_away() {
    // The turn's time is cut to the session's lifetime, so the turn is stopped there, a stop
    // like any other, and the mount is told on the turn's thread to throw the writes away.
    let sandbox = sandbox(EpochTicker::new(Duration::from_millis(5)));
    let kept = RefCell::new(Kept::default());
    let mut m = open(
        &sandbox,
        &kept,
        SessionConfig {
            lifetime: Some(Duration::from_millis(300)),
            ..SessionConfig::default()
        },
    );
    let _ = m.run_turn(turn("z"), |seq, req| kept.borrow_mut().answer(seq, req));
    assert_eq!(m.ended(), Some(&SessionEnd::Lifetime));
    drop(m);
    assert_eq!(kept.into_inner().log, ["close keeps=false"]);
}

#[test]
fn a_snapshot_is_refused_while_a_file_is_open_and_the_session_goes_on() {
    let sandbox = sandbox(EpochTicker::manual());
    let kept = RefCell::new(Kept::default());
    let mut m = open(&sandbox, &kept, SessionConfig::default());
    m.run_turn(turn("n"), |seq, req| kept.borrow_mut().answer(seq, req))
        .unwrap();
    assert!(m.begin_checkpoint().is_err());
    assert_eq!(m.ended(), None);
    m.close_with_handler(&mut |seq, req| kept.borrow_mut().answer(seq, req));
    drop(m);
    assert_eq!(kept.into_inner().log, ["sync", "close keeps=true"]);
}
