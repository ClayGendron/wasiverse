#![cfg(unix)]
//! A host's own handler for a signal Wasmtime catches a program's faults with. Any code in the
//! process may install one at any time, as Python's faulthandler does, and it need not pass the
//! signal on. One installed before the engine starts is passed what is not a program's fault,
//! and every trap still comes back as a trap. One installed after it would receive the program's
//! fault and end or hang the process, so the program's code is refused instead, before it runs.

use std::process::Command;
use std::time::Duration;
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, RunConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::CoreError;
use wasiverse_core::session::{SessionMachine, TurnConfig};
use wasiverse_core::step::{HostReply, HostRequest};

/// Every signal a trap is raised with on some platform wasiverse builds for.
const SIGNALS: [libc::c_int; 4] = [libc::SIGSEGV, libc::SIGBUS, libc::SIGILL, libc::SIGFPE];

/// The child runs only when this names its case, so the test's own process keeps its handlers.
const CHILD_ENV: &str = "WASIVERSE_TEST_SIGNAL_CHILD";

/// The exit code of a handler that ends the process, as a handler that does not pass the signal
/// on would.
const KILLED_BY_HOST_HANDLER: i32 = 86;

extern "C" fn end_the_process(_signum: libc::c_int) {
    // SAFETY: `_exit` is async-signal-safe.
    unsafe { libc::_exit(KILLED_BY_HOST_HANDLER) }
}

/// Put a handler that ends the process on every trap signal, and hand back the actions it took
/// the place of.
fn install_host_handlers() -> Vec<(libc::c_int, libc::sigaction)> {
    SIGNALS
        .iter()
        .map(|&signum| {
            // SAFETY: the action is fully set before it is installed, its handler only calls
            // `_exit`, and `old` is a zeroed value of the right type for the one it replaces.
            unsafe {
                let mut action: libc::sigaction = std::mem::zeroed();
                action.sa_sigaction = end_the_process as *const () as usize;
                libc::sigemptyset(&mut action.sa_mask);
                let mut old: libc::sigaction = std::mem::zeroed();
                assert_eq!(libc::sigaction(signum, &action, &mut old), 0);
                (signum, old)
            }
        })
        .collect()
}

fn put_back(old: &[(libc::c_int, libc::sigaction)]) {
    for (signum, action) in old {
        // SAFETY: `action` is the action `sigaction` itself handed back for this signal.
        unsafe { assert_eq!(libc::sigaction(*signum, action, std::ptr::null_mut()), 0) };
    }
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
    .expect("sandbox engine")
}

fn noop(seq: u64, _: HostRequest) -> HostReply {
    HostReply::Slept { seq }
}

fn run(sandbox: &SandboxEngine, wat_text: &str) -> Result<Option<String>, CoreError> {
    let wasm = wat::parse_str(wat_text).unwrap();
    sandbox
        .run_wasm(&wasm, RunConfig::default(), noop)
        .map(|out| out.termination.trapped_string())
}

/// One program for each way a trap is raised: a trap instruction, memory out of bounds, the
/// stack's end, a division, a conversion, and a table, with the reason each is stopped for.
const TRAPS: [(&str, &str); 7] = [
    (
        r#"(module (func (export "_start") unreachable))"#,
        "wasm `unreachable` instruction executed",
    ),
    (
        r#"(module (memory 1) (func (export "_start") (drop (i32.load (i32.const 70000)))))"#,
        "out of bounds memory access",
    ),
    (
        r#"(module (memory 1) (func (export "_start") (i32.store (i32.const -1) (i32.const 1))))"#,
        "out of bounds memory access",
    ),
    (
        r#"(module (func $f (call $f)) (func (export "_start") (call $f)))"#,
        "stack overflow",
    ),
    (
        r#"(module (func (export "_start") (drop (i32.div_s (i32.const 1) (i32.const 0)))))"#,
        "integer divide by zero",
    ),
    (
        r#"(module (func (export "_start") (drop (i32.trunc_f32_s (f32.const nan)))))"#,
        "wasm trap: invalid conversion to integer",
    ),
    (
        r#"(module (table 1 funcref) (type $t (func))
             (func (export "_start") (call_indirect (type $t) (i32.const 5))))"#,
        "wasm trap: undefined element: out of bounds table access",
    ),
];

fn every_trap_is_a_trap(sandbox: &SandboxEngine) {
    for (wat_text, want) in TRAPS {
        let got = run(sandbox, wat_text);
        assert_eq!(got.ok().flatten().as_deref(), Some(want), "{wat_text}");
    }
}

fn every_trap_is_refused(sandbox: &SandboxEngine) {
    for (wat_text, _) in TRAPS {
        let got = run(sandbox, wat_text);
        assert!(
            matches!(got, Err(CoreError::TrapHandlerReplaced { .. })),
            "{wat_text}: {got:?}"
        );
    }
}

/// A session whose turn `u` and whose shutdown reach `unreachable`; its other turns return at
/// once.
const REACTOR: &str = r#"
(module
  (memory (export "memory") 1)
  (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
  (func (export "checkpoint") (param i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) unreachable)
  (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
    (if (i32.eq (i32.load8_u (local.get $ptr)) (i32.const 117))
      (then unreachable))
    (i32.const 0)))
"#;

fn open(sandbox: &SandboxEngine) -> Result<SessionMachine, CoreError> {
    let wasm = wat::parse_str(REACTOR).unwrap();
    let pre = sandbox.prepare_arbitrary_wasm(&wasm, true, None).unwrap();
    let config = SessionConfig {
        idle_timeout: Some(Duration::from_secs(60)),
        ..SessionConfig::default()
    };
    sandbox.open_session(pre, config, noop)
}

fn turn(code: &str) -> TurnConfig {
    TurnConfig {
        code: code.as_bytes().to_vec(),
        ..TurnConfig::default()
    }
}

/// A program that calls the host, then reaches `unreachable` once the host answers.
const CALLS_THE_HOST_THEN_TRAPS: &str = r#"
(module
  (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (func (export "host_alloc") (param i32) (result i32) (i32.const 2048))
  (func (export "_start")
    (drop (call $door (i32.const 0) (i32.const 4) (i32.const 64) (i32.const 68)))
    unreachable))
"#;

/// Handlers installed after the engine started: each program, each session's turn, and the
/// session's shutdown is refused, and none reaches them. Put back, programs run again.
fn after() {
    let sandbox = engine();
    every_trap_is_a_trap(&sandbox);
    let mut session = open(&sandbox).expect("open a session");
    session.run_turn(turn("i"), noop).expect("a first turn");

    let old = install_host_handlers();
    every_trap_is_refused(&sandbox);
    std::thread::scope(|scope| {
        scope
            .spawn(|| every_trap_is_refused(&sandbox))
            .join()
            .unwrap();
    });
    let refused = session.run_turn(turn("u"), noop);
    assert!(
        matches!(refused, Err(CoreError::TrapHandlerReplaced { .. })),
        "{:?}",
        refused.map(|out| out.termination)
    );
    assert!(matches!(
        open(&sandbox),
        Err(CoreError::TrapHandlerReplaced { .. })
    ));
    let message = run(&sandbox, TRAPS[0].0).unwrap_err().to_string();
    assert!(
        message.contains("SIGSEGV")
            && message.contains("Install your handler for")
            && message.contains("before the engine starts"),
        "{message}"
    );
    put_back(&old);

    let mut session = open(&sandbox).expect("open a session");
    let trapped = session
        .run_turn(turn("u"), noop)
        .expect("a turn that traps");
    assert_eq!(
        trapped.termination.trapped_string().as_deref(),
        Some("wasm `unreachable` instruction executed")
    );
    every_trap_is_a_trap(&sandbox);

    // A host that installs a handler while it answers a program's call: the program never runs
    // on after the answer.
    let wasm = wat::parse_str(CALLS_THE_HOST_THEN_TRAPS).unwrap();
    let config = RunConfig {
        host_door_enabled: true,
        ..RunConfig::default()
    };
    let mut installed = Vec::new();
    let refused = sandbox.run_wasm(&wasm, config, |seq, request| match request {
        HostRequest::ToolCall { .. } => {
            installed = install_host_handlers();
            HostReply::ToolCall {
                seq,
                response: Some(Vec::new()),
            }
        }
        _ => HostReply::Slept { seq },
    });
    assert!(!installed.is_empty(), "the program called the host");
    assert!(
        matches!(refused, Err(CoreError::TrapHandlerReplaced { .. })),
        "{:?}",
        refused.map(|out| out.termination)
    );
    put_back(&installed);

    // A session closed while a handler is in place ends without its shutdown running.
    let mut session = open(&sandbox).expect("open a session");
    session.run_turn(turn("i"), noop).expect("a turn");
    install_host_handlers();
    session.close();
    println!("refused, never killed");
}

/// Handlers installed before the engine started, as pytest's faulthandler is: Wasmtime passes
/// on only what is not a program's fault, so every trap is a trap.
fn before() {
    install_host_handlers();
    let sandbox = engine();
    every_trap_is_a_trap(&sandbox);
    std::thread::scope(|scope| {
        scope
            .spawn(|| every_trap_is_a_trap(&sandbox))
            .join()
            .unwrap();
    });
    let mut session = open(&sandbox).expect("open a session");
    let trapped = session
        .run_turn(turn("u"), noop)
        .expect("a turn that traps");
    assert_eq!(
        trapped.termination.trapped_string().as_deref(),
        Some("wasm `unreachable` instruction executed")
    );
    println!("every trap came back as a trap");
}

/// How many signals the host's counting handler has received.
static COUNTED: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

extern "C" fn count_the_signal(_signum: libc::c_int) {
    COUNTED.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
}

/// A host's handler that passes nothing on and only counts, as a crash reporter would record,
/// installed before the engine starts. Every trap is a trap, and a fault that is not a
/// program's, here each signal raised by the host itself, is passed on to it by the engine.
fn chained() {
    for &signum in &SIGNALS {
        // SAFETY: the action is fully set before it is installed, and its handler only adds to
        // an atomic counter, which is async-signal-safe.
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = count_the_signal as *const () as usize;
            libc::sigemptyset(&mut action.sa_mask);
            assert_eq!(libc::sigaction(signum, &action, std::ptr::null_mut()), 0);
        }
    }
    let sandbox = engine();
    every_trap_is_a_trap(&sandbox);
    assert_eq!(COUNTED.load(std::sync::atomic::Ordering::SeqCst), 0);
    for &signum in &SIGNALS {
        // SAFETY: `raise` sends the signal to this thread, whose handlers all return.
        assert_eq!(unsafe { libc::raise(signum) }, 0);
    }
    assert_eq!(
        COUNTED.load(std::sync::atomic::Ordering::SeqCst),
        SIGNALS.len()
    );
    every_trap_is_a_trap(&sandbox);
    println!("every trap a trap, and every other fault passed on");
}

/// Each trap signal's handler put back at the same address without `flag`, as `signal()` puts
/// back the handler it handed out, and the actions it took the place of.
fn put_back_without(flag: libc::c_int) -> Vec<(libc::c_int, libc::sigaction)> {
    SIGNALS
        .iter()
        .map(|&signum| {
            // SAFETY: `old` is a zeroed value of the right type, which `sigaction` fills with the
            // current action; the new action is that action with one flag less.
            unsafe {
                let mut old: libc::sigaction = std::mem::zeroed();
                assert_eq!(libc::sigaction(signum, std::ptr::null(), &mut old), 0);
                let mut action = old;
                action.sa_flags &= !flag;
                assert_eq!(libc::sigaction(signum, &action, std::ptr::null_mut()), 0);
                (signum, old)
            }
        })
        .collect()
}

/// The engine's own handler put back without `SA_SIGINFO`. Where the kernel then passes the
/// handler no fault's details, as Linux does on 64-bit Arm, the engine would read its registers
/// from nothing and the process would crash. The address is the same and the flag is not, so
/// every program is refused before it runs. Put back as it was, programs run again.
fn flags() {
    let sandbox = engine();
    every_trap_is_a_trap(&sandbox);
    let old = put_back_without(libc::SA_SIGINFO);
    every_trap_is_refused(&sandbox);
    put_back(&old);
    every_trap_is_a_trap(&sandbox);
    println!("refused, never killed");
}

fn in_child(case: &str, test: &str, want: &str) {
    let out = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", test, "--nocapture", "--test-threads=1"])
        .env(CHILD_ENV, case)
        .output()
        .expect("spawn the child");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_ne!(
        out.status.code(),
        Some(KILLED_BY_HOST_HANDLER),
        "a program's fault reached the host's handler\n{stdout}\n{stderr}"
    );
    assert!(out.status.success(), "{:?}\n{stdout}\n{stderr}", out.status);
    assert!(stdout.contains(want), "{stdout}\n{stderr}");
}

const AFTER: &str =
    "a_handler_installed_after_the_engine_refuses_the_program_and_never_receives_its_fault";
const BEFORE: &str = "a_handler_installed_before_the_engine_leaves_every_trap_a_trap";

#[test]
fn a_handler_installed_after_the_engine_refuses_the_program_and_never_receives_its_fault() {
    match std::env::var(CHILD_ENV).as_deref() {
        Ok("after") => after(),
        Ok(_) => {}
        Err(_) => in_child("after", AFTER, "refused, never killed"),
    }
}

#[test]
fn a_handler_installed_before_the_engine_leaves_every_trap_a_trap() {
    match std::env::var(CHILD_ENV).as_deref() {
        Ok("before") => before(),
        Ok(_) => {}
        Err(_) => in_child("before", BEFORE, "every trap came back as a trap"),
    }
}

const FLAGS: &str = "a_handler_put_back_without_its_fault_details_refuses_the_program";

#[test]
fn a_handler_put_back_without_its_fault_details_refuses_the_program() {
    match std::env::var(CHILD_ENV).as_deref() {
        Ok("flags") => flags(),
        Ok(_) => {}
        Err(_) => in_child("flags", FLAGS, "refused, never killed"),
    }
}

const CHAINED: &str =
    "a_handler_installed_before_the_engine_is_passed_every_fault_that_is_not_a_programs";

#[test]
fn a_handler_installed_before_the_engine_is_passed_every_fault_that_is_not_a_programs() {
    match std::env::var(CHILD_ENV).as_deref() {
        Ok("chained") => chained(),
        Ok(_) => {}
        Err(_) => in_child(
            "chained",
            CHAINED,
            "every trap a trap, and every other fault passed on",
        ),
    }
}
