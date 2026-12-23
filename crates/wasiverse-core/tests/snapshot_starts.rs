//! What a start from a snapshot gives a program, however the engine puts the snapshot's memory
//! under it: the same bytes each time, writes of its own, and new pages of zeros.

use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{Entrypoint, PoolConfig, RunConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::Termination;
use wasiverse_core::snapshot_memory::SnapshotMemory;
use wasiverse_core::step::{HostReply, HostRequest, Step, StepMachine};

const PAGE: usize = 65536;

/// The program's own memory is one page that starts with a 1. `run` sends the host the first byte
/// of its memory and the last byte of its last page, waits, fills the memory with 9s, grows it by
/// a page, and exits with the sum of the first and the last byte of the new page.
const PROGRAM: &str = r#"(module
  (import "wasiverse_host" "call" (func $call (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (data (i32.const 0) "\01")
  (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
  (func (export "run") (result i32)
    (local $end i32)
    (local.set $end (i32.mul (memory.size) (i32.const 65536)))
    (i32.store8 (i32.const 1) (i32.load8_u (i32.sub (local.get $end) (i32.const 1))))
    (drop (call $call (i32.const 0) (i32.const 2) (i32.const 16) (i32.const 20)))
    (memory.fill (i32.const 0) (i32.const 9) (local.get $end))
    (drop (memory.grow (i32.const 1)))
    (i32.add (i32.load8_u (local.get $end))
             (i32.load8_u (i32.add (local.get $end) (i32.const 65535))))))"#;

/// The tests look at the whole process's mappings, so they take turns.
fn alone() -> MutexGuard<'static, ()> {
    static ALONE: Mutex<()> = Mutex::new(());
    ALONE.lock().unwrap_or_else(PoisonError::into_inner)
}

fn engine(pool: PoolConfig) -> SandboxEngine {
    let cache = CacheConfig {
        dir: None,
        ..CacheConfig::default()
    };
    SandboxEngine::with_ticker(pool, cache, EpochTicker::manual()).unwrap()
}

/// A snapshot of three pages: a 5, zeros, and a 6 at its very end.
fn snapshot() -> Arc<SnapshotMemory> {
    let mut bytes = vec![0; 3 * PAGE];
    bytes[0] = 5;
    bytes[3 * PAGE - 1] = 6;
    Arc::new(SnapshotMemory::new(bytes))
}

/// Start the program, and give the run as it waits for the host with the two bytes it sent.
fn started(sandbox: &SandboxEngine, from: Option<&Arc<SnapshotMemory>>) -> (StepMachine, Vec<u8>) {
    let wasm = wat::parse_str(PROGRAM).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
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
            request: HostRequest::ToolCall { frame },
            ..
        } => (run, frame),
        other => panic!("the program calls the host first: {other:?}"),
    }
}

fn finished(mut run: StepMachine) -> (Termination, usize) {
    let mut reply = Some(HostReply::ToolCall {
        seq: 1,
        response: None,
    });
    loop {
        match run.step(reply.take()).unwrap() {
            Step::Yielded { .. } => {}
            Step::Done(out) => return (out.termination, out.peak_memory_bytes),
            other => panic!("the program ends after its one call: {other:?}"),
        }
    }
}

/// How many of the process's mappings are of a snapshot's file, and how many such files it holds.
#[cfg(target_os = "linux")]
fn mapped_and_held() -> (usize, usize) {
    let maps = std::fs::read_to_string("/proc/self/maps").unwrap();
    let held = std::fs::read_dir("/proc/self/fd")
        .unwrap()
        .filter_map(|fd| std::fs::read_link(fd.ok()?.path()).ok())
        .filter(|to| to.to_string_lossy().contains("wasiverse-snapshot"))
        .count();
    (maps.matches("wasiverse-snapshot").count(), held)
}

fn pools() -> [PoolConfig; 2] {
    [PoolConfig::on_demand(), PoolConfig::default()]
}

#[test]
fn each_start_has_the_snapshots_memory_and_its_writes_reach_no_other() {
    let _alone = alone();
    for pool in pools() {
        let sandbox = engine(pool);
        let snapshot = snapshot();
        for _ in 0..4 {
            // The second starts while the first still waits, and ends before it.
            let (first, sent) = started(&sandbox, Some(&snapshot));
            assert_eq!(sent, [5, 6]);
            let (second, sent) = started(&sandbox, Some(&snapshot));
            assert_eq!(sent, [5, 6]);
            for run in [second, first] {
                let (termination, peak) = finished(run);
                assert_eq!(termination, Termination::Exited(0), "a new page is zeros");
                assert_eq!(peak, 4 * PAGE);
            }
            // A run with no snapshot has the program's own memory, in a pool's used pages too.
            let (plain, sent) = started(&sandbox, None);
            assert_eq!(sent, [1, 0]);
            assert_eq!(finished(plain), (Termination::Exited(0), 2 * PAGE));
        }
        assert_eq!(
            (snapshot[0], snapshot[1], snapshot[3 * PAGE - 1]),
            (5, 0, 6)
        );
    }
}

/// A snapshot started from once is copied, and has no second copy of its memory made for it. A
/// pool clears its pages by what it put there itself, so there every start copies.
#[cfg(target_os = "linux")]
#[test]
fn from_the_second_start_on_a_snapshot_is_mapped_and_not_copied() {
    let _alone = alone();
    let sandbox = engine(PoolConfig::on_demand());
    let snapshot = snapshot();
    let (first, _) = started(&sandbox, Some(&snapshot));
    assert_eq!(mapped_and_held(), (0, 0));
    let (second, _) = started(&sandbox, Some(&snapshot));
    assert_eq!(mapped_and_held(), (1, 1));
    let (third, _) = started(&sandbox, Some(&snapshot));
    assert_eq!(mapped_and_held(), (2, 1), "the starts share one file");
    drop(snapshot);
    assert_eq!(mapped_and_held(), (2, 0), "the file goes with the snapshot");
    for run in [first, second, third] {
        assert_eq!(finished(run).0, Termination::Exited(0));
    }
    assert_eq!(mapped_and_held(), (0, 0));

    let pooled = engine(PoolConfig::default());
    let snapshot = self::snapshot();
    let runs: Vec<_> = (0..3)
        .map(|_| started(&pooled, Some(&snapshot)).0)
        .collect();
    assert_eq!(mapped_and_held(), (0, 0));
    drop(runs);
}

/// Starts at once from one snapshot: some copy while one makes the file, and all are right.
#[test]
fn starts_at_the_same_time_from_one_snapshot_are_all_right() {
    let _alone = alone();
    let sandbox = engine(PoolConfig::on_demand());
    let mut bytes = vec![3; 256 * PAGE];
    bytes[256 * PAGE - 1] = 4;
    let snapshot = Arc::new(SnapshotMemory::new(bytes));
    std::thread::scope(|scope| {
        for _ in 0..8 {
            scope.spawn(|| {
                for _ in 0..4 {
                    let (run, sent) = started(&sandbox, Some(&snapshot));
                    assert_eq!(sent, [3, 4]);
                    assert_eq!(finished(run).0, Termination::Exited(0));
                }
            });
        }
    });
}
