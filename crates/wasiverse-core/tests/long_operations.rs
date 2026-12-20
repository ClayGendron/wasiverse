#![forbid(unsafe_code)]
//! The session's long operations, a snapshot and a shutdown, each split into a begin and an end
//! under the session's lock and the program's own work between them with no lock. While the
//! work runs the machine is in a phase of its own, and every read answers from that phase.

use std::time::{Duration, Instant};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::CoreError;
use wasiverse_core::session::{
    Closing, Expired, SessionEnd, SessionMachine, SessionPhase, ShutdownOutcome, TurnConfig,
};
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::step::{HostReply, HostRequest};

/// A session program whose turn `q` quits and whose every other turn returns at once.
const REACTOR: &str = r#"
(module
  (memory (export "memory") 1)
  (global $heap (mut i32) (i32.const 1024))
  (func (export "host_alloc") (param $len i32) (result i32)
    (local $ptr i32)
    (local.set $ptr (global.get $heap))
    (global.set $heap (i32.add (local.get $ptr) (local.get $len)))
    (local.get $ptr))
  (func (export "checkpoint") (param i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) (i32.const 0))
  (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
    (if (i32.eq (i32.load8_u (local.get $ptr)) (i32.const 113))
      (then (return (i32.const 263))))
    (i32.const 0)))
"#;

fn open(sandbox: &SandboxEngine) -> SessionMachine {
    let wasm = wat::parse_str(REACTOR).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let config = SessionConfig {
        idle_timeout: Some(Duration::from_secs(60)),
        ..SessionConfig::default()
    };
    sandbox
        .open_session(pre, config, |seq, _| HostReply::Slept { seq })
        .unwrap()
}

fn engine() -> SandboxEngine {
    SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap()
}

fn turn(code: &str) -> TurnConfig {
    TurnConfig {
        code: code.as_bytes().to_vec(),
        ..TurnConfig::default()
    }
}

fn noop(seq: u64, _: HostRequest) -> HostReply {
    HostReply::Slept { seq }
}

/// Far past every bound the session has.
fn far(m: &SessionMachine) -> Instant {
    m.due_at().unwrap() + Duration::from_secs(3600)
}

#[test]
fn a_snapshots_begin_puts_the_machine_in_snapshotting_and_reads_answer_from_it() {
    let sandbox = engine();
    let mut m = open(&sandbox);
    m.run_turn(turn("i"), noop).unwrap();
    let late = far(&m);
    let work = m.begin_checkpoint().unwrap();
    assert_eq!(m.phase(), SessionPhase::Snapshotting);
    assert_eq!(m.ended(), None);
    assert_eq!(m.stopping_reason(), None);
    assert_eq!(m.shutdown_outcome(), None);
    assert!(
        matches!(m.expire_if_due(late), Expired::Off),
        "the timer leaves a snapshot alone"
    );
    assert!(matches!(
        m.start_turn_step(turn("i")),
        Err(CoreError::SessionEnded { .. })
    ));
    let ran = work.run();
    let (made, shutdown) = m.end_checkpoint(ran, SnapshotProvenance::default());
    assert!(made.is_ok(), "{:?}", made.err());
    assert!(shutdown.is_none());
    assert_eq!(m.phase(), SessionPhase::Open);
}

#[test]
fn a_close_recorded_during_a_snapshot_is_done_at_its_end_with_its_shutdown() {
    let sandbox = engine();
    let mut m = open(&sandbox);
    m.run_turn(turn("i"), noop).unwrap();
    let work = m.begin_checkpoint().unwrap();
    assert!(matches!(m.begin_close(), Closing::Recorded));
    assert_eq!(
        m.phase(),
        SessionPhase::Snapshotting,
        "the close only records"
    );
    let (made, shutdown) = m.end_checkpoint(work.run(), SnapshotProvenance::default());
    assert!(made.is_ok());
    let shutdown = shutdown.expect("the snapshot's end hands over the close's shutdown");
    assert_eq!(m.phase(), SessionPhase::Stopping);
    assert_eq!(m.stopping_reason(), Some(&SessionEnd::Closed));
    m.end_shutdown(shutdown.run(&mut noop));
    assert_eq!(m.ended(), Some(&SessionEnd::Closed));
    assert_eq!(m.shutdown_outcome(), Some(&ShutdownOutcome::Clean));
}

#[test]
fn a_closes_shutdown_runs_in_stopping_with_the_reason_to_come() {
    let sandbox = engine();
    let mut m = open(&sandbox);
    let late = far(&m);
    let Closing::Shutdown(work) = m.begin_close() else {
        panic!("an open session's close hands over its shutdown");
    };
    assert_eq!(m.phase(), SessionPhase::Stopping);
    assert_eq!(m.ended(), None);
    assert_eq!(m.stopping_reason(), Some(&SessionEnd::Closed));
    assert!(matches!(m.expire_if_due(late), Expired::Off));
    assert!(matches!(m.begin_close(), Closing::Recorded));
    m.end_shutdown(work.run(&mut noop));
    assert_eq!(m.phase(), SessionPhase::Ended);
    assert_eq!(m.ended(), Some(&SessionEnd::Closed));
    assert_eq!(m.shutdown_outcome(), Some(&ShutdownOutcome::Clean));
    assert!(matches!(m.begin_close(), Closing::Ended));
}

#[test]
fn a_quits_shutdown_is_handed_back_by_the_turns_end() {
    let sandbox = engine();
    let mut m = open(&sandbox);
    let mut stepper = m.start_turn_step(turn("q")).unwrap();
    let finished = loop {
        match stepper.step(None).unwrap() {
            wasiverse_core::session::TurnStep::Done(fin) => break fin,
            wasiverse_core::session::TurnStep::Yielded => {}
            wasiverse_core::session::TurnStep::NeedsHost { .. } => panic!("no host call"),
        }
    };
    let (out, shutdown) = m.return_turn(finished);
    assert!(out.ended_session);
    let shutdown = shutdown.expect("a quit's shutdown is handed back");
    assert_eq!(m.phase(), SessionPhase::Stopping);
    assert_eq!(m.stopping_reason(), Some(&SessionEnd::Quit));
    m.end_shutdown(shutdown.run(&mut noop));
    assert_eq!(m.ended(), Some(&SessionEnd::Quit));
}

#[test]
fn a_close_recorded_around_a_turns_end_ends_it_closed_whichever_side_wins() {
    // A close recorded before the program runs stops the turn, and the shutdown is skipped. One
    // recorded once the program has run its turn to its end, before the session takes it back,
    // is a close of the session that follows: the shutdown the caller is handed runs, and this
    // program's returns at once.
    for close_first in [true, false] {
        let sandbox = engine();
        let mut m = open(&sandbox);
        let mut stepper = m.start_turn_step(turn("i")).unwrap();
        if close_first {
            assert!(matches!(m.begin_close(), Closing::Recorded));
        }
        let finished = loop {
            match stepper.step(None) {
                Ok(wasiverse_core::session::TurnStep::Done(fin)) => break Some(fin),
                Ok(_) => {}
                Err(_) => break None,
            }
        };
        if !close_first {
            assert!(matches!(m.begin_close(), Closing::Recorded));
        }
        let closing = match finished {
            Some(fin) => m.return_turn(fin).1,
            None => {
                m.abort_in_flight_turn(SessionEnd::Closed);
                None
            }
        };
        assert_eq!(closing.is_some(), !close_first, "close first {close_first}");
        if let Some(work) = closing {
            assert_eq!(m.phase(), SessionPhase::Stopping);
            assert_eq!(m.stopping_reason(), Some(&SessionEnd::Closed));
            let done = work.run(&mut |_, req| panic!("the shutdown asked for {req:?}"));
            m.end_shutdown(done);
        }
        assert_eq!(
            m.ended(),
            Some(&SessionEnd::Closed),
            "close first {close_first}"
        );
        let outcome = if close_first {
            ShutdownOutcome::Skipped
        } else {
            ShutdownOutcome::Clean
        };
        assert_eq!(
            m.shutdown_outcome(),
            Some(&outcome),
            "close first {close_first}"
        );
    }
}

#[test]
fn a_shutdown_the_program_refuses_ends_skipped() {
    let sandbox = engine();
    let refusing = REACTOR.replace(
        r#"(func (export "shutdown") (result i32) (i32.const 0))"#,
        r#"(func (export "shutdown") (result i32) (i32.const -1))"#,
    );
    assert_ne!(refusing, REACTOR);
    let wasm = wat::parse_str(&refusing).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let mut m = sandbox
        .open_session(pre, SessionConfig::default(), noop)
        .unwrap();
    m.run_turn(turn("i"), noop).unwrap();
    let Closing::Shutdown(work) = m.begin_close() else {
        panic!("an open session's close hands over its shutdown");
    };
    m.end_shutdown(work.run(&mut noop));
    assert_eq!(m.ended(), Some(&SessionEnd::Closed));
    assert_eq!(m.shutdown_outcome(), Some(&ShutdownOutcome::Skipped));
}
