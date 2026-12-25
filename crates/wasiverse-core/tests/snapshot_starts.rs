//! What a start from a snapshot gives a program, however the engine puts the snapshot's memory
//! under it: the same bytes each time, writes of its own, and new pages of zeros.

use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{Entrypoint, PoolConfig, RunConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::Termination;
use wasiverse_core::session::{SessionMachine, TurnConfig};
use wasiverse_core::snapshot_memory::{
    MOST_SHARED_SNAPSHOTS, SMALLEST_SHARED_SNAPSHOT, SnapshotMemory,
};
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

/// The turn of a session's program whose own memory is one page: it exits with the first byte of
/// its memory, and leaves a 9 there.
const SESSION: &str = r#"(module
  (memory (export "memory") 1)
  (data (i32.const 0) "\01")
  (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
  (func (export "checkpoint") (param i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) (i32.const 0))
  (func (export "turn") (param i32 i32) (result i32)
    (i32.load8_u (i32.const 0))
    (i32.store8 (i32.const 0) (i32.const 9))))"#;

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

/// The length of [`snapshot`], in bytes.
const LEN: usize = SMALLEST_SHARED_SNAPSHOT;

/// The smallest snapshot whose starts share its memory: a 5, zeros, and a 6 at its very end.
fn snapshot() -> Arc<SnapshotMemory> {
    snapshot_of(LEN)
}

fn snapshot_of(len: usize) -> Arc<SnapshotMemory> {
    let mut bytes = vec![0; len];
    bytes[0] = 5;
    bytes[len - 1] = 6;
    Arc::new(SnapshotMemory::of(bytes))
}

/// Start the program, and give the run as it waits for the host with the two bytes it sent.
fn started(sandbox: &SandboxEngine, from: Option<&Arc<SnapshotMemory>>) -> (StepMachine, Vec<u8>) {
    started_as(PROGRAM, sandbox, from)
}

fn started_as(
    program: &str,
    sandbox: &SandboxEngine,
    from: Option<&Arc<SnapshotMemory>>,
) -> (StepMachine, Vec<u8>) {
    try_started_as(program, sandbox, from).unwrap()
}

/// As `started_as`, or why the program did not start.
fn try_started_as(
    program: &str,
    sandbox: &SandboxEngine,
    from: Option<&Arc<SnapshotMemory>>,
) -> Result<(StepMachine, Vec<u8>), String> {
    let wasm = wat::parse_str(program).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let config = RunConfig {
        entrypoint: Entrypoint::ReactorRun,
        host_door_enabled: true,
        snapshot_image: from.map(Arc::clone),
        ..RunConfig::default()
    };
    let mut run = sandbox.start_step_machine(pre, config).unwrap();
    match run.step(None).map_err(|e| format!("{e:?}"))? {
        Step::NeedsHost {
            request: HostRequest::ToolCall { frame },
            ..
        } => Ok((run, frame)),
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

fn session(sandbox: &SandboxEngine, from: Option<&Arc<SnapshotMemory>>) -> SessionMachine {
    let wasm = wat::parse_str(SESSION).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, true).unwrap();
    let config = SessionConfig {
        snapshot_image: from.map(Arc::clone),
        ..SessionConfig::default()
    };
    let slept = |seq, _: HostRequest| HostReply::Slept { seq };
    sandbox.open_session(pre, config, slept).unwrap()
}

/// What a turn of `session` exits with.
fn turn(session: &mut SessionMachine) -> i32 {
    let config = TurnConfig {
        code: b"x".to_vec(),
        ..TurnConfig::default()
    };
    let slept = |seq, _: HostRequest| HostReply::Slept { seq };
    match session.run_turn(config, slept).unwrap().termination {
        Termination::Exited(code) => i32::from(code),
        other => panic!("the turn exits: {other:?}"),
    }
}

/// How many of the process's mappings are of a snapshot's file, and how many such files it holds.
/// Only Linux has such files.
fn mapped_and_held() -> (usize, usize) {
    if !cfg!(target_os = "linux") {
        return (0, 0);
    }
    let maps = std::fs::read_to_string("/proc/self/maps").unwrap();
    let held = std::fs::read_dir("/proc/self/fd")
        .unwrap()
        .filter_map(|fd| std::fs::read_link(fd.ok()?.path()).ok())
        .filter(|to| to.to_string_lossy().contains("wasiverse-snapshot"))
        .count();
    (maps.matches("wasiverse-snapshot").count(), held)
}

/// `shared` on Linux, and no mapping and no file elsewhere, where every start copies.
fn where_shared(shared: (usize, usize)) -> (usize, usize) {
    if cfg!(target_os = "linux") {
        shared
    } else {
        (0, 0)
    }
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
                assert_eq!(peak, LEN + PAGE);
            }
            // A run with no snapshot has the program's own memory, in a pool's used pages too.
            let (plain, sent) = started(&sandbox, None);
            assert_eq!(sent, [1, 0]);
            assert_eq!(finished(plain), (Termination::Exited(0), 2 * PAGE));
        }
        assert_eq!((snapshot[0], snapshot[1], snapshot[LEN - 1]), (5, 0, 6));
    }
}

/// A snapshot's memory is held once, in its file, and each start maps it. A pool clears its pages by
/// what it put there itself, so there every start copies.
#[test]
fn a_snapshot_is_held_once_and_every_start_maps_it() {
    let _alone = alone();
    let sandbox = engine(PoolConfig::on_demand());
    let snapshot = snapshot();
    let itself = where_shared((1, 1));
    assert_eq!(mapped_and_held(), itself);
    let (first, _) = started(&sandbox, Some(&snapshot));
    assert_eq!(mapped_and_held(), where_shared((2, 1)));
    let (second, _) = started(&sandbox, Some(&snapshot));
    let one_file = where_shared((3, 1));
    assert_eq!(mapped_and_held(), one_file, "the starts share one file");
    drop(snapshot);
    let no_file = where_shared((2, 0));
    assert_eq!(
        mapped_and_held(),
        no_file,
        "the file goes with the snapshot"
    );
    for run in [first, second] {
        assert_eq!(finished(run).0, Termination::Exited(0));
    }
    assert_eq!(mapped_and_held(), (0, 0));

    let pooled = engine(PoolConfig::default());
    let snapshot = self::snapshot();
    let runs: Vec<_> = (0..3)
        .map(|_| started(&pooled, Some(&snapshot)).0)
        .collect();
    assert_eq!(mapped_and_held(), itself);
    drop(runs);
}

/// Starts at once from one snapshot are all right.
#[test]
fn starts_at_the_same_time_from_one_snapshot_are_all_right() {
    let _alone = alone();
    let sandbox = engine(PoolConfig::on_demand());
    let mut bytes = vec![3; 256 * PAGE];
    bytes[256 * PAGE - 1] = 4;
    let snapshot = Arc::new(SnapshotMemory::of(bytes));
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

/// Sessions start as runs do: mapped where each has memory of its own, and copied in a pool, whose
/// next program must find nothing of the snapshot.
#[test]
fn sessions_from_one_snapshot_share_it_outside_a_pool_alone() {
    let _alone = alone();
    let snapshot = snapshot();
    let sandbox = engine(PoolConfig::on_demand());
    let mut open = Vec::new();
    for mapped in [(2, 1), (3, 1)] {
        open.push(session(&sandbox, Some(&snapshot)));
        assert_eq!(mapped_and_held(), where_shared(mapped));
    }
    for session in &mut open {
        assert_eq!((turn(session), turn(session)), (5, 9));
    }
    drop((open, snapshot));
    assert_eq!(mapped_and_held(), (0, 0));

    let pooled = engine(PoolConfig {
        total_core_instances: 1,
        ..PoolConfig::default()
    });
    let snapshot = self::snapshot();
    for _ in 0..3 {
        let mut one = session(&pooled, Some(&snapshot));
        assert_eq!(mapped_and_held(), where_shared((1, 1)));
        assert_eq!(turn(&mut one), 5);
        drop(one);
        // The next program in the one slot has its own memory, and zeros in a page it adds.
        let (plain, sent) = started(&pooled, None);
        assert_eq!(sent, [1, 0]);
        assert_eq!(finished(plain), (Termination::Exited(0), 2 * PAGE));
    }
}

/// A snapshot under a program whose own memory is longer leaves nothing of the program's past it.
#[test]
fn memory_past_a_shorter_snapshot_is_zeros() {
    let _alone = alone();
    let longer = PROGRAM
        .replace("(export \"memory\") 1)", "(export \"memory\") 17)")
        .replace(
            "(data (i32.const 0) \"\\01\")",
            "(data (i32.const 1114111) \"\\01\")",
        );
    let sandbox = engine(PoolConfig::on_demand());
    let snapshot = snapshot();
    assert_eq!(17 * PAGE, LEN + PAGE);
    assert_eq!(started_as(&longer, &sandbox, None).1, [0, 1]);
    for _ in 0..3 {
        assert_eq!(started_as(&longer, &sandbox, Some(&snapshot)).1, [5, 0]);
    }
}

/// Each shared snapshot holds an open file, so only so many are shared at once, and never a small
/// one. One past them is kept apart, and its starts copy, until a shared one is dropped.
#[test]
fn only_so_many_snapshots_hold_a_file() {
    let _alone = alone();
    let sandbox = engine(PoolConfig::on_demand());
    let start = |snapshot: &Arc<SnapshotMemory>| {
        let (run, sent) = started(&sandbox, Some(snapshot));
        assert_eq!(sent, [5, 6]);
        drop(run);
    };
    let small = snapshot_of(LEN - PAGE);
    let mut snapshots: Vec<_> = (0..MOST_SHARED_SNAPSHOTS + 2).map(|_| snapshot()).collect();
    for snapshot in std::iter::once(&small).chain(&snapshots) {
        start(snapshot);
    }
    let held = |files| assert_eq!(mapped_and_held(), where_shared((files, files)));
    held(MOST_SHARED_SNAPSHOTS);
    let last = snapshots.pop().unwrap();
    snapshots.remove(0);
    held(MOST_SHARED_SNAPSHOTS - 1);
    start(&last);
    held(MOST_SHARED_SNAPSHOTS);
    drop((snapshots, last));
    held(0);
}

/// Run the test `name` of this file again in a process of its own, under the shell's `limit`.
#[cfg(target_os = "linux")]
fn again_under(limit: &str, name: &str) {
    let done = std::process::Command::new("sh")
        .args(["-c", &format!("{limit} && exec \"$0\" --exact {name}")])
        .arg(std::env::current_exe().unwrap())
        .env("WASIVERSE_TEST_UNDER_A_LIMIT", "1")
        .output()
        .unwrap();
    let said = String::from_utf8_lossy(&done.stdout);
    assert!(
        done.status.success() && said.contains("1 passed"),
        "{:?}\n{said}\n{}",
        done.status,
        String::from_utf8_lossy(&done.stderr)
    );
}

#[cfg(target_os = "linux")]
fn under_a_limit() -> bool {
    std::env::var_os("WASIVERSE_TEST_UNDER_A_LIMIT").is_some()
}

/// The kernel ends a process that makes a file past its limit, so under a limit below the
/// snapshot every start copies.
#[cfg(target_os = "linux")]
#[test]
fn starts_copy_where_no_file_may_be_as_large_as_the_snapshot() {
    if !under_a_limit() {
        // Half of the snapshot, whichever of the two units a shell counts in.
        return again_under(
            "ulimit -f 512",
            "starts_copy_where_no_file_may_be_as_large_as_the_snapshot",
        );
    }
    let sandbox = engine(PoolConfig::on_demand());
    let snapshot = snapshot();
    for _ in 0..4 {
        let (run, sent) = started(&sandbox, Some(&snapshot));
        assert_eq!(sent, [5, 6]);
        assert_eq!(mapped_and_held(), (0, 0));
        drop(run);
    }
}

/// With no open file left a start copies, and a later one shares once there is one again.
#[cfg(target_os = "linux")]
#[test]
fn starts_copy_while_no_file_can_be_opened_and_share_after() {
    if !under_a_limit() {
        return again_under(
            "ulimit -n 64",
            "starts_copy_while_no_file_can_be_opened_and_share_after",
        );
    }
    let sandbox = engine(PoolConfig::on_demand());
    drop(started(&sandbox, None));
    let mut taken = Vec::new();
    while let Ok(file) = std::fs::File::open("/dev/null") {
        taken.push(file);
    }
    let snapshot = snapshot();
    let start = || {
        let (run, sent) = started(&sandbox, Some(&snapshot));
        assert_eq!(sent, [5, 6]);
        run
    };
    for _ in 0..3 {
        drop(start());
    }
    drop(taken);
    assert_eq!(mapped_and_held(), (0, 0));
    let _shares = start();
    assert_eq!(mapped_and_held(), (2, 1));
}

/// Have the kernel refuse this thread, and no other, each mapping of `len` bytes with one of these
/// `flags`, with the error `with`.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
fn refuse_mappings(len: usize, flags: &[i32], with: i32) {
    const LOAD: u16 = (libc::BPF_LD | libc::BPF_W | libc::BPF_ABS) as u16;
    const SAME: u16 = (libc::BPF_JMP | libc::BPF_JEQ | libc::BPF_K) as u16;
    const GIVE: u16 = (libc::BPF_RET | libc::BPF_K) as u16;
    let op = |code, jt, jf, k| libc::sock_filter { code, jt, jf, k };
    let others = u8::try_from(flags.len()).unwrap();
    // The call's number, then the low half of its second and of its fourth argument.
    let mut filter = vec![
        op(LOAD, 0, 0, 0),
        op(SAME, 0, 3 + others, u32::try_from(libc::SYS_mmap).unwrap()),
        op(LOAD, 0, 0, 24),
        op(SAME, 0, 1 + others, u32::try_from(len).unwrap()),
        op(LOAD, 0, 0, 40),
    ];
    for (at, flags) in flags.iter().enumerate() {
        let to_refusal = others - u8::try_from(at).unwrap();
        filter.push(op(SAME, to_refusal, 0, flags.cast_unsigned()));
    }
    filter.push(op(GIVE, 0, 0, libc::SECCOMP_RET_ALLOW));
    filter.push(op(
        GIVE,
        0,
        0,
        libc::SECCOMP_RET_ERRNO | with.cast_unsigned(),
    ));
    let program = libc::sock_fprog {
        len: u16::try_from(filter.len()).unwrap(),
        filter: filter.as_mut_ptr(),
    };
    let (on, off): (libc::c_ulong, libc::c_ulong) = (1, 0);
    let mode = libc::c_ulong::from(libc::SECCOMP_MODE_FILTER);
    // SAFETY: both calls change this thread alone, and `program` names a filter of its length.
    let set = unsafe {
        libc::prctl(libc::PR_SET_NO_NEW_PRIVS, on, off, off, off) == 0
            && libc::prctl(libc::PR_SET_SECCOMP, mode, &raw const program) == 0
    };
    assert!(set, "{}", std::io::Error::last_os_error());
}

/// Before Linux 6.7 the kernel refuses a shared mapping of a file that is sealed against writes,
/// though it could only be read. The starts share the snapshot there too.
#[cfg(target_os = "linux")]
#[test]
fn starts_share_a_snapshot_where_a_sealed_file_takes_no_shared_mapping() {
    let _alone = alone();
    std::thread::scope(|scope| {
        scope.spawn(|| {
            let sandbox = engine(PoolConfig::on_demand());
            refuse_mappings(LEN, &[libc::MAP_SHARED], libc::EPERM);
            let snapshot = snapshot();
            let mut runs = Vec::new();
            for mapped in 2..5 {
                let (run, sent) = started(&sandbox, Some(&snapshot));
                assert_eq!(sent, [5, 6]);
                runs.push(run);
                assert_eq!(mapped_and_held(), (mapped, 1));
            }
        });
    });
}

/// A snapshot that outlives its engine keeps nothing of it. A pool holds a tebibyte of addresses.
#[cfg(target_os = "linux")]
#[test]
fn a_snapshot_keeps_no_engine() {
    let _alone = alone();
    let addresses = || {
        let pages = std::fs::read_to_string("/proc/self/statm").unwrap();
        pages.split(' ').next().unwrap().parse::<usize>().unwrap() >> 18
    };
    let before = addresses();
    let snapshot = snapshot();
    let pooled = engine(PoolConfig::default());
    for _ in 0..2 {
        assert_eq!(started(&pooled, Some(&snapshot)).1, [5, 6]);
    }
    assert!(addresses() > before + 32, "a pool takes more than 32 GiB");
    drop(pooled);
    assert!(addresses() < before + 32, "the pool is still there");
    assert_eq!(snapshot[0], 5);
}

/// Where the kernel does not lay the file under a start, that start and the later ones copy. Where
/// it then gives no fresh pages in the file's place either, that one start ends with an error.
#[cfg(target_os = "linux")]
#[test]
fn starts_copy_once_the_kernel_refused_a_mapping() {
    let _alone = alone();
    let fixed = libc::MAP_PRIVATE | libc::MAP_FIXED;
    for refused in [&[fixed][..], &[fixed, fixed | libc::MAP_ANONYMOUS][..]] {
        std::thread::scope(|scope| {
            scope.spawn(|| {
                let sandbox = engine(PoolConfig::on_demand());
                let snapshot = snapshot();
                drop(started(&sandbox, None));
                refuse_mappings(LEN, refused, libc::ENOMEM);
                let first = try_started_as(PROGRAM, &sandbox, Some(&snapshot));
                let fault = first.err().unwrap_or_default();
                let no_memory = format!("code: {}", libc::ENOMEM);
                assert_eq!(fault.contains(&no_memory), refused.len() == 2, "{fault}");
                assert_eq!(fault.is_empty(), refused.len() == 1, "{fault}");
                for _ in 0..2 {
                    let (run, sent) = started(&sandbox, Some(&snapshot));
                    assert_eq!(sent, [5, 6]);
                    assert_eq!(mapped_and_held(), (1, 1));
                    drop(run);
                }
            });
        });
    }
}
