#![forbid(unsafe_code)]
//! A session's life below the front door. Its idle time and lifetime are decided by the
//! machine at a moment the test names, and the queue of sessions the timer watches is swept by
//! hand on a queue each test builds for itself. A snapshot and a shutdown are each split into a
//! begin and an end, with a phase of their own between. And each way a session ends says what
//! becomes of a file its program still holds open on a mount the caller serves.

use std::cell::RefCell;
use std::sync::Arc;
use std::time::{Duration, Instant};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{Entrypoint, PoolConfig, RunConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::{CoreError, Termination};
use wasiverse_core::expiry::Expiry;
use wasiverse_core::session::{
    Closing, Expired, SessionEnd, SessionMachine, SessionPhase, SharedMachine, ShutdownOutcome,
    TurnConfig, TurnStep, TurnStepFinished,
};
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::snapshot_memory::SnapshotMemory;
use wasiverse_core::step::{HostReply, HostRequest, Step};
use wasiverse_core::wasi_p1::{
    Errno, FileStat, FsError, FsReply, FsRequest, MountBackend, MountSpec, OpenedHandle,
};

/// A session program whose turn `q` quits, whose turn `d` asks the host for a tool call, so a
/// stepped turn parks on it, and whose every other turn returns at once.
const REACTOR: &str = r#"
(module
  (import "wasiverse_host" "call" (func $call (param i32 i32 i32 i32) (result i32)))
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
    (if (i32.eq (i32.load8_u (local.get $ptr)) (i32.const 100))
      (then (drop (call $call (local.get $ptr) (local.get $len) (i32.const 16) (i32.const 20)))))
    (i32.const 0)))
"#;

fn engine_with(pool: PoolConfig, ticker: EpochTicker) -> SandboxEngine {
    SandboxEngine::with_ticker(
        pool,
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        ticker,
    )
    .unwrap()
}

fn engine() -> SandboxEngine {
    engine_with(PoolConfig::on_demand(), EpochTicker::manual())
}

fn open(sandbox: &SandboxEngine, idle: Option<u64>, lifetime: Option<u64>) -> SessionMachine {
    let wasm = wat::parse_str(REACTOR).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let config = SessionConfig {
        host_door_enabled: true,
        idle_timeout: idle.map(Duration::from_secs),
        lifetime: lifetime.map(Duration::from_secs),
        ..SessionConfig::default()
    };
    sandbox
        .open_session(pre, config, |seq, _| HostReply::Slept { seq })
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

/// A run waiting on its host has already copied its image, so what is left is the caller's own.
#[test]
fn a_run_lets_go_of_its_image_once_it_has_started() {
    let sandbox = engine();
    let wasm = wat::parse_str(
        r#"(module
             (import "wasiverse_host" "call" (func $call (param i32 i32 i32 i32) (result i32)))
             (memory (export "memory") 1)
             (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
             (func (export "run") (result i32)
               (call $call (i32.const 0) (i32.const 1) (i32.const 16) (i32.const 20))))"#,
    )
    .unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let image = Arc::new(SnapshotMemory::of(vec![7; 65536]));
    let config = RunConfig {
        entrypoint: Entrypoint::ReactorRun,
        host_door_enabled: true,
        snapshot_image: Some(Arc::clone(&image)),
        ..RunConfig::default()
    };
    let mut run = sandbox.start_step_machine(pre, config).unwrap();
    let Step::NeedsHost { request, .. } = run.step(None).unwrap() else {
        panic!("the run asks the host for a tool call");
    };
    assert!(
        matches!(request, HostRequest::ToolCall { frame } if frame == [7]),
        "the call sends a byte of the image"
    );
    assert_eq!(Arc::strong_count(&image), 1);
}

/// A caller may be late to step a turn it started, as one that waits for a thread is. The turn's
/// time limit runs from its first step.
#[test]
fn a_turns_time_limit_runs_from_its_first_step() {
    let ticker = EpochTicker::manual();
    let sandbox = engine_with(PoolConfig::on_demand(), ticker.clone());
    let mut m = open(&sandbox, None, None);
    let limit = Duration::from_secs(1);
    let config = TurnConfig {
        deadline: Some(limit),
        ..turn("i")
    };
    let mut stepper = m.start_turn_step(config).unwrap();
    ticker.advance(2 * ticker.ticks_for_duration(limit));
    let finished = loop {
        if let TurnStep::Done(finished) = stepper.step(None).unwrap() {
            break finished;
        }
    };
    let (out, _) = m.return_turn(finished);
    assert_eq!(out.termination, Termination::Exited(0));
    assert_eq!(m.ended(), None);
}

/// The session's lifetime runs while a turn waits for its first step. Past it, no code runs.
#[test]
fn a_turn_first_stepped_past_the_lifetime_runs_nothing() {
    let sandbox = engine();
    for code in ["i", "d"] {
        let mut m = open(&sandbox, None, Some(1));
        let mut stepper = m.start_turn_step(turn(code)).unwrap();
        std::thread::sleep(Duration::from_millis(1100));
        let TurnStep::Done(finished) = stepper.step(None).unwrap() else {
            panic!("the turn {code:?} ran");
        };
        let (out, _) = m.return_turn(finished);
        assert_eq!(out.termination, Termination::Deadline, "{code:?}");
        assert_eq!(out.fuel_used, Some(0), "{code:?}");
        assert_eq!(m.ended(), Some(&SessionEnd::Lifetime), "{code:?}");
    }
}

// ---- idle time, lifetime, and the timer's queue ----

fn due(m: &SessionMachine) -> Instant {
    m.due_at().expect("a session with a bound has a due time")
}

#[test]
fn an_idle_session_ends_idle_at_its_due_time_and_skips_its_shutdown() {
    let sandbox = engine();
    let mut m = open(&sandbox, Some(60), None);
    let at = due(&m);
    let early = at.checked_sub(Duration::from_nanos(1)).unwrap();
    assert!(matches!(m.expire_if_due(early), Expired::NotYet(when) if when == at));
    assert_eq!(m.ended(), None);
    let Expired::Ended(released) = m.expire_if_due(at) else {
        panic!("a session at its idle due time ends");
    };
    drop(released);
    assert_eq!(m.ended(), Some(&SessionEnd::Idle));
    assert_eq!(m.shutdown_outcome(), Some(&ShutdownOutcome::Skipped));
    assert_eq!(m.phase(), SessionPhase::Ended);
    assert!(matches!(m.expire_if_due(at), Expired::Off));
}

#[test]
fn the_lifetime_wins_when_both_bounds_are_due() {
    let sandbox = engine();
    let mut m = open(&sandbox, Some(1), Some(2));
    let past_both = m.lifetime_ends_at().unwrap() + Duration::from_secs(1);
    assert!(matches!(m.expire_if_due(past_both), Expired::Ended(_)));
    assert_eq!(m.ended(), Some(&SessionEnd::Lifetime));
}

#[test]
fn a_session_with_no_bound_is_never_due() {
    let sandbox = engine();
    let mut m = open(&sandbox, None, None);
    assert_eq!(m.due_at(), None);
    assert!(matches!(
        m.expire_if_due(Instant::now() + Duration::from_secs(1 << 30)),
        Expired::Off
    ));
    assert_eq!(m.ended(), None);
}

#[test]
fn a_turn_is_never_expired_even_parked_and_idle_counts_from_its_end() {
    let sandbox = engine();
    let mut m = open(&sandbox, Some(60), Some(3600));
    let opened_due = due(&m);
    let far = m.lifetime_ends_at().unwrap() + Duration::from_secs(60);
    let mut stepper = m.start_turn_step(turn("d")).unwrap();
    let TurnStep::NeedsHost { seq, .. } = stepper.step(None).unwrap() else {
        panic!("the turn asks the host for a tool call");
    };
    assert_eq!(m.phase(), SessionPhase::InTurn);
    assert!(matches!(m.expire_if_due(far), Expired::Off));
    assert_eq!(m.ended(), None, "a parked turn is not expired");
    let mut reply = Some(HostReply::ToolCall {
        seq,
        response: None,
    });
    let finished = loop {
        match stepper.step(reply.take()).unwrap() {
            TurnStep::Done(fin) => break fin,
            TurnStep::Yielded => {}
            TurnStep::NeedsHost { .. } => panic!("the turn asks the host once"),
        }
    };
    m.finish_turn_step(finished);
    let after_turn = due(&m);
    assert!(after_turn > opened_due, "idle counts from the turn's end");
    assert!(matches!(m.expire_if_due(opened_due), Expired::NotYet(when) if when == after_turn));
    assert_eq!(m.ended(), None);
}

#[test]
fn idle_counts_from_a_snapshot() {
    let sandbox = engine();
    let mut m = open(&sandbox, Some(60), None);
    m.run_turn(turn("i"), |seq, _| HostReply::Slept { seq })
        .unwrap();
    let before = due(&m);
    m.checkpoint(SnapshotProvenance::default()).unwrap();
    let after = due(&m);
    assert!(after > before, "idle counts from the snapshot");
    assert!(matches!(m.expire_if_due(before), Expired::NotYet(_)));
}

fn shared_on(sandbox: &SandboxEngine, queue: &Arc<Expiry>, idle: u64) -> SharedMachine {
    SharedMachine::queued_on(open(sandbox, Some(idle), None), Arc::clone(queue))
}

#[test]
fn a_sweep_skips_a_held_machine_and_queues_it_again() {
    let sandbox = engine();
    let queue = Expiry::manual();
    let s = shared_on(&sandbox, &queue, 60);
    let at = s.with(|m| due(m));
    assert_eq!(queue.due_of(s.number()), Some(at));
    let ended = s.with(|_held| queue.sweep(at));
    assert_eq!(ended, 0, "a machine whose lock is held is not touched");
    assert_eq!(s.with(|m| m.ended().map(ToString::to_string)), None);
    let again = queue.due_of(s.number()).expect("queued again");
    assert!(again > at, "it is looked at again later");
    assert_eq!(queue.sweep(again), 1);
    assert_eq!(
        s.with(|m| m.ended().map(ToString::to_string)),
        Some("idle".into())
    );
    assert_eq!(queue.len(), 0);
}

#[test]
fn a_dropped_sessions_entry_is_gone_at_once() {
    let sandbox = engine();
    let queue = Expiry::manual();
    let s = shared_on(&sandbox, &queue, 60);
    let at = s.with(|m| due(m));
    drop(s);
    assert_eq!(queue.len(), 0, "the drop took the entry off");
    assert_eq!(queue.sweep(at), 0);
}

/// A waiter told that the timer ended a session finds what the session held already freed:
/// here, the writable grant it registered. The waiter reads the grant as it wakes, while the
/// sweep that ended the session runs on another thread.
#[test]
fn a_waiter_wakes_only_once_the_timer_freed_the_session() {
    use wasiverse_core::config::HostGrant;
    use wasiverse_core::grants::{GrantJudgeContext, judge_host_grants};
    use wasiverse_core::platform::path_identity;
    use wasiverse_core::process::process;
    let sandbox = engine();
    let queue = Expiry::manual();
    let folder = tempfile::TempDir::new().unwrap();
    let id = path_identity(folder.path()).unwrap();
    let granted = move || process().live_dirs.lock().unwrap().is_writable_active(&id);
    for _ in 0..20 {
        let grant = HostGrant {
            host_path: folder.path().to_path_buf(),
            guest_path: "/data".to_string(),
            writable: true,
        };
        let guard = judge_host_grants(&[grant], &GrantJudgeContext::default()).unwrap();
        let machine = open(&sandbox, Some(60), None).with_grant_guard(guard);
        let s = SharedMachine::queued_on(machine, Arc::clone(&queue));
        assert!(granted());
        let at = s.with(|m| due(m));
        let waiter = {
            let s = s.clone();
            std::thread::spawn(move || {
                let reason = s.wait_ended(Duration::from_secs(60));
                (reason, granted())
            })
        };
        // The waiter holds the session's lock for each look, and the timer only tries it and
        // queues the session again a little later when it is held; each sweep here is later
        // than the last, past that retry, until one ends the session.
        let sweeper = {
            let queue = Arc::clone(&queue);
            std::thread::spawn(move || {
                (1..1000u64)
                    .map(|k| queue.sweep(at + Duration::from_secs(2 * k)))
                    .find(|ended| *ended > 0)
            })
        };
        assert_eq!(sweeper.join().unwrap(), Some(1));
        let (reason, still_granted) = waiter.join().unwrap();
        assert_eq!(reason, Some(SessionEnd::Idle));
        assert!(!still_granted, "the grant was freed before the waiter woke");
    }
}

#[test]
fn an_ended_sessions_entry_is_gone_at_once() {
    let sandbox = engine();
    let queue = Expiry::manual();
    let s = shared_on(&sandbox, &queue, 60);
    assert_eq!(queue.len(), 1);
    s.with(|m| m.close());
    assert_eq!(queue.due_of(s.number()), None);
    assert_eq!(queue.len(), 0);
}

#[test]
fn two_sessions_due_at_one_moment_both_end() {
    let sandbox = engine();
    let queue = Expiry::manual();
    let a = shared_on(&sandbox, &queue, 60);
    let b = shared_on(&sandbox, &queue, 60);
    let moment = a.with(|m| due(m)).max(b.with(|m| due(m)));
    assert_eq!(queue.sweep(moment), 2);
    for s in [&a, &b] {
        assert_eq!(
            s.with(|m| m.ended().map(ToString::to_string)),
            Some("idle".into())
        );
        assert_eq!(
            s.with(|m| m.shutdown_outcome().cloned()),
            Some(ShutdownOutcome::Skipped)
        );
    }
}

#[test]
fn a_turn_takes_the_session_off_the_queue_and_its_end_queues_it_again() {
    let sandbox = engine();
    let queue = Expiry::manual();
    let s = shared_on(&sandbox, &queue, 60);
    let opened = s.with(|m| due(m));
    let mut stepper = s.with(|m| m.start_turn_step(turn("i"))).unwrap();
    assert_eq!(queue.sweep(opened), 0);
    assert_eq!(
        queue.due_of(s.number()),
        None,
        "a session in a turn is taken off"
    );
    let finished = loop {
        if let TurnStep::Done(fin) = stepper.step(None).unwrap() {
            break fin;
        }
    };
    s.with(|m| m.finish_turn_step(finished));
    let after = s.with(|m| due(m));
    assert_eq!(queue.due_of(s.number()), Some(after));
}

// ---- snapshot and shutdown ----

/// Far past every bound the session has.
fn far(m: &SessionMachine) -> Instant {
    m.due_at().unwrap() + Duration::from_secs(3600)
}

#[test]
fn a_snapshots_begin_puts_the_machine_in_snapshotting_and_reads_answer_from_it() {
    let sandbox = engine();
    let mut m = open(&sandbox, Some(60), None);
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
    let ran = work.run(SnapshotProvenance::default());
    let (made, shutdown) = m.end_checkpoint(ran);
    assert!(made.is_ok(), "{:?}", made.err());
    assert!(shutdown.is_none());
    assert_eq!(m.phase(), SessionPhase::Open);
}

#[test]
fn a_close_recorded_during_a_snapshot_is_done_at_its_end_with_its_shutdown() {
    let sandbox = engine();
    let mut m = open(&sandbox, Some(60), None);
    m.run_turn(turn("i"), noop).unwrap();
    let work = m.begin_checkpoint().unwrap();
    assert!(matches!(m.begin_close(), Closing::Recorded));
    assert_eq!(
        m.phase(),
        SessionPhase::Snapshotting,
        "the close only records"
    );
    let (made, shutdown) = m.end_checkpoint(work.run(SnapshotProvenance::default()));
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
    let mut m = open(&sandbox, Some(60), None);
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
    let mut m = open(&sandbox, Some(60), None);
    let mut stepper = m.start_turn_step(turn("q")).unwrap();
    let finished = loop {
        match stepper.step(None).unwrap() {
            TurnStep::Done(fin) => break fin,
            TurnStep::Yielded => {}
            TurnStep::NeedsHost { .. } => panic!("no host call"),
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
        let mut m = open(&sandbox, Some(60), None);
        let mut stepper = m.start_turn_step(turn("i")).unwrap();
        if close_first {
            assert!(matches!(m.begin_close(), Closing::Recorded));
        }
        let finished = loop {
            match stepper.step(None) {
                Ok(TurnStep::Done(fin)) => break Some(fin),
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

// ---- what an ending does with an open file on a served mount ----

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
                OpenedHandle::new(FOLDER, FileStat::directory(2, 0))
            } else {
                OpenedHandle::new(FILE, FileStat::regular(1, 0, 0))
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

fn single_slot(ticker: EpochTicker) -> SandboxEngine {
    engine_with(PoolConfig::single_slot(), ticker)
}

/// A scribe session over a `Kept` mount at `/work`, with `config` for the rest.
fn open_scribe(
    sandbox: &SandboxEngine,
    kept: &RefCell<Kept>,
    config: SessionConfig,
) -> SessionMachine {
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

fn scribe_turn(code: &str) -> TurnConfig {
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
    let mut stepper = m.start_turn_step(scribe_turn(code)).unwrap();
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
    let sandbox = single_slot(EpochTicker::manual());
    let kept = RefCell::new(Kept::default());
    let mut m = open_scribe(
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
        let sandbox = single_slot(EpochTicker::manual());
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
        m.run_turn(scribe_turn("n"), |seq, req| {
            kept.borrow_mut().answer(seq, req)
        })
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
        let sandbox = single_slot(EpochTicker::new(Duration::from_millis(5)));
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
            .run_turn(scribe_turn(code), |seq, req| {
                kept.borrow_mut().answer(seq, req)
            })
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
    let sandbox = single_slot(EpochTicker::manual());
    let kept = RefCell::new(Kept::default());
    let mut m = open_scribe(&sandbox, &kept, SessionConfig::default());
    m.run_turn(scribe_turn("n"), |seq, req| {
        kept.borrow_mut().answer(seq, req)
    })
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
        let sandbox = single_slot(EpochTicker::manual());
        let kept = RefCell::new(Kept::default());
        let mut m = open_scribe(
            &sandbox,
            &kept,
            SessionConfig {
                lifetime: (ending == "lifetime").then(|| Duration::from_secs(3600)),
                ..SessionConfig::default()
            },
        );
        m.run_turn(scribe_turn("n"), |seq, req| {
            kept.borrow_mut().answer(seq, req)
        })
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
    let sandbox = single_slot(EpochTicker::new(Duration::from_millis(5)));
    let kept = RefCell::new(Kept::default());
    let mut m = open_scribe(
        &sandbox,
        &kept,
        SessionConfig {
            lifetime: Some(Duration::from_millis(300)),
            ..SessionConfig::default()
        },
    );
    let _ = m.run_turn(scribe_turn("z"), |seq, req| {
        kept.borrow_mut().answer(seq, req)
    });
    assert_eq!(m.ended(), Some(&SessionEnd::Lifetime));
    drop(m);
    assert_eq!(kept.into_inner().log, ["close keeps=false"]);
}

#[test]
fn a_snapshot_is_refused_while_a_file_is_open_and_the_session_goes_on() {
    let sandbox = single_slot(EpochTicker::manual());
    let kept = RefCell::new(Kept::default());
    let mut m = open_scribe(&sandbox, &kept, SessionConfig::default());
    m.run_turn(scribe_turn("n"), |seq, req| {
        kept.borrow_mut().answer(seq, req)
    })
    .unwrap();
    assert!(m.begin_checkpoint().is_err());
    assert_eq!(m.ended(), None);
    m.close_with_handler(&mut |seq, req| kept.borrow_mut().answer(seq, req));
    drop(m);
    assert_eq!(kept.into_inner().log, ["sync", "close keeps=true"]);
}
