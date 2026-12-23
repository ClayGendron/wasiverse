//! A program whose runs write the same pages first has them copied before it starts, once a few of
//! its runs were looked at. The program reads what it would without that.
#![cfg(target_os = "linux")]

use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{Entrypoint, PoolConfig, RunConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::Termination;
use wasiverse_core::session::{SessionMachine, TurnConfig};
use wasiverse_core::snapshot_memory::{SMALLEST_SHARED_SNAPSHOT, SnapshotMemory};
use wasiverse_core::step::{HostReply, HostRequest, Step, StepMachine};

/// How many runs are looked at before pages are copied ahead.
const LOOKED_AT: usize = 8;

/// The program's memory is sixteen pages of 64 KiB, each with a 1 at its start. `run` waits for the
/// host, and then adds one to the first byte of each of the first two of them, and of every 4 KiB
/// between, 32 in all. It exits with the sum of the two it found at their starts.
/// `turn` does the same with no wait.
const PROGRAM: &str = r#"(module
  (import "wasiverse_host" "call" (func $call (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 16)
  DATA
  (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
  (func (export "checkpoint") (param i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) (i32.const 0))
  (func $write (result i32)
    (local $at i32) (local $sum i32)
    GROW
    (local.set $sum (i32.add (i32.load8_u (i32.const 0)) (i32.load8_u (i32.const 65536))))
    (loop $next
      (i32.store8 (local.get $at) (i32.add (i32.load8_u (local.get $at)) (i32.const 1)))
      (local.set $at (i32.add (local.get $at) (i32.const 4096)))
      (br_if $next (i32.lt_u (local.get $at) (i32.const END))))
    (local.get $sum))
  (func (export "run") (result i32)
    (drop (call $call (i32.const 0) (i32.const 2) (i32.const 16) (i32.const 20)))
    (call $write))
  (func (export "turn") (param i32 i32) (result i32) (call $write)))"#;

/// What the program's writes make its own, in KiB.
const WRITTEN: usize = 128;

/// The tests look at the whole process's mappings, so they take turns.
fn alone() -> MutexGuard<'static, ()> {
    static ALONE: Mutex<()> = Mutex::new(());
    ALONE.lock().unwrap_or_else(PoisonError::into_inner)
}

fn engine() -> SandboxEngine {
    let cache = CacheConfig {
        dir: None,
        ..CacheConfig::default()
    };
    SandboxEngine::with_ticker(PoolConfig::on_demand(), cache, EpochTicker::manual()).unwrap()
}

fn program() -> Vec<u8> {
    program_with("", "", 131_072)
}

/// The program with a `field` more, whose writes begin with `grow` and end before `end`.
fn program_with(field: &str, grow: &str, end: usize) -> Vec<u8> {
    let data: String = (0..16)
        .map(|n| format!("(data (i32.const {}) \"\\01\")", n * 65536))
        .collect();
    let text = PROGRAM
        .replace("DATA", &(data + field))
        .replace("GROW", grow)
        .replace("END", &end.to_string());
    wat::parse_str(text).unwrap()
}

/// How many KiB of the mappings of the file named `file` are the process's own copies.
fn copied(file: &str) -> usize {
    let smaps = std::fs::read_to_string("/proc/self/smaps").unwrap();
    let mut of_the_file = false;
    let mut kib = 0;
    for line in smaps.lines() {
        if let Some(n) = line.strip_prefix("Anonymous:") {
            if of_the_file {
                kib += n.trim().trim_end_matches(" kB").parse::<usize>().unwrap();
            }
        } else if line.contains('-') && !line.split(' ').next().unwrap().ends_with(':') {
            of_the_file = line.contains(file);
        }
    }
    kib
}

/// The files that instances' memories are mapped from: the program's own, and a snapshot's.
const OWN: &str = "memfd:wasm-memory-image";
const SNAPSHOT: &str = "memfd:wasiverse-snapshot";

/// Start `wasm`, and give the run as it waits for the host.
fn waiting(
    sandbox: &SandboxEngine,
    wasm: &[u8],
    from: Option<&Arc<SnapshotMemory>>,
) -> StepMachine {
    let (module, _) = sandbox.load_or_compile_wasm(wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let config = RunConfig {
        entrypoint: Entrypoint::ReactorRun,
        host_door_enabled: true,
        snapshot_image: from.map(Arc::clone),
        ..RunConfig::default()
    };
    let mut run = sandbox.start_step_machine(pre, config).unwrap();
    match run.step(None).unwrap() {
        Step::NeedsHost {
            request: HostRequest::ToolCall { .. },
            ..
        } => run,
        other => panic!("the program calls the host first: {other:?}"),
    }
}

/// Let the run go on to its end.
fn finish(mut run: StepMachine) -> Termination {
    let mut reply = Some(HostReply::ToolCall {
        seq: 1,
        response: None,
    });
    loop {
        match run.step(reply.take()).unwrap() {
            Step::Yielded { .. } => {}
            Step::Done(out) => return out.termination,
            other => panic!("the program ends after its one call: {other:?}"),
        }
    }
}

/// How many KiB of `file`'s mappings are copies as each of `runs` runs waits for the host.
fn copied_at_starts(
    sandbox: &SandboxEngine,
    from: Option<&Arc<SnapshotMemory>>,
    file: &str,
    runs: usize,
    ends_with: u8,
) -> Vec<usize> {
    let one = |_| {
        let run = waiting(sandbox, &program(), from);
        let kib = copied(file);
        assert_eq!(finish(run), Termination::Exited(ends_with));
        kib
    };
    (0..runs).map(one).collect()
}

#[test]
fn a_run_starts_with_the_pages_copied_that_the_runs_before_it_wrote() {
    let _alone = alone();
    let sandbox = engine();
    let kib = copied_at_starts(&sandbox, None, OWN, LOOKED_AT + 3, 2);
    assert_eq!(kib[..LOOKED_AT], [0; LOOKED_AT]);
    assert_eq!(kib[LOOKED_AT..], [WRITTEN; 3]);
}

/// A run's memory may have grown by the time it is looked at, and a later one starts smaller.
#[test]
fn a_program_that_grows_its_memory_has_the_pages_copied_that_it_starts_with() {
    let _alone = alone();
    let sandbox = engine();
    let grows = program_with("", "(drop (memory.grow (i32.const 1)))", 17 * 65536);
    let one = |_| {
        let run = waiting(&sandbox, &grows, None);
        let kib = copied(OWN);
        assert_eq!(finish(run), Termination::Exited(2));
        kib
    };
    let kib: Vec<usize> = (0..LOOKED_AT + 2).map(one).collect();
    assert_eq!(kib[..LOOKED_AT], [0; LOOKED_AT]);
    // The program's file ends with the first 4 KiB of the last of the sixteen.
    assert_eq!(kib[LOOKED_AT..], [15 * 64 + 4; 2]);
}

/// An engine remembers 64 programs. One that runs now and then is not forgotten for the others.
#[test]
fn a_program_that_runs_among_many_others_keeps_its_pages_copied() {
    let _alone = alone();
    let sandbox = engine();
    copied_at_starts(&sandbox, None, OWN, LOOKED_AT, 2);
    for n in 0..70 {
        let other = program_with(&format!("(global i32 (i32.const {n}))"), "", 131_072);
        finish(waiting(&sandbox, &other, None));
        if n == 40 {
            assert_eq!(copied_at_starts(&sandbox, None, OWN, 1, 2), [WRITTEN]);
        }
    }
    assert_eq!(copied_at_starts(&sandbox, None, OWN, 1, 2), [WRITTEN]);
}

#[test]
fn a_start_from_a_snapshot_has_the_pages_copied_that_such_starts_wrote() {
    let _alone = alone();
    let sandbox = engine();
    let mut bytes = vec![0; SMALLEST_SHARED_SNAPSHOT];
    (bytes[0], bytes[65536]) = (5, 6);
    let snapshot = Arc::new(SnapshotMemory::new(bytes));
    // The first start copies the whole snapshot, so only the later ones say which pages they wrote.
    let kib = copied_at_starts(&sandbox, Some(&snapshot), SNAPSHOT, LOOKED_AT + 3, 11);
    assert_eq!(kib[..=LOOKED_AT], [0; LOOKED_AT + 1]);
    assert_eq!(kib[LOOKED_AT + 1..], [WRITTEN; 2]);
    // The program's own starts are other starts.
    assert_eq!(copied_at_starts(&sandbox, None, OWN, 1, 2), [0]);
}

fn session(sandbox: &SandboxEngine) -> SessionMachine {
    let (module, _) = sandbox.load_or_compile_wasm(&program(), None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let slept = |seq, _: HostRequest| HostReply::Slept { seq };
    sandbox
        .open_session(pre, SessionConfig::default(), slept)
        .unwrap()
}

#[test]
fn a_session_opens_with_the_pages_copied_that_first_turns_wrote() {
    let _alone = alone();
    let sandbox = engine();
    let slept = |seq, _: HostRequest| HostReply::Slept { seq };
    let mut kib = Vec::new();
    for _ in 0..LOOKED_AT + 2 {
        let mut session = session(&sandbox);
        kib.push(copied(OWN));
        for sum in [2, 4] {
            let out = session.run_turn(TurnConfig::default(), slept).unwrap();
            assert_eq!(out.termination, Termination::Exited(sum));
        }
    }
    assert_eq!(kib[..LOOKED_AT], [0; LOOKED_AT]);
    assert_eq!(kib[LOOKED_AT..], [WRITTEN; 2]);
}
