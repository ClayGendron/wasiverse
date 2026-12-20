#![forbid(unsafe_code)]
//! A session's idle time and lifetime, decided by the machine at a moment the test names, and
//! the queue of sessions the timer watches, swept by hand on a queue each test builds for itself.
//! No test sleeps or reads a duration: each moment is one the machine itself reports.

use std::sync::Arc;
use std::time::{Duration, Instant};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::expiry::Expiry;
use wasiverse_core::session::{
    Expired, SessionEnd, SessionMachine, SessionPhase, SharedMachine, ShutdownOutcome, TurnConfig,
    TurnStep,
};
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::step::HostReply;

/// A session program whose turn `i` returns at once and whose turn `d` asks the host for a tool
/// call, so a stepped turn parks on it.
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
    (if (i32.eq (i32.load8_u (local.get $ptr)) (i32.const 100))
      (then (drop (call $call (local.get $ptr) (local.get $len) (i32.const 16) (i32.const 20)))))
    (i32.const 0)))
"#;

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
