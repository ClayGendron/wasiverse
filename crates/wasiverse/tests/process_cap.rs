#![forbid(unsafe_code)]
//! The counts the process keeps across every front door in it: the bound on the tool calls left
//! running, and the snapshots made. They are checked in a test program of their own, since a
//! test elsewhere that made a call or a snapshot would move them. With them, the other checks of
//! a snapshot with a small program of the test's own: one over a limit, and the origin of one
//! made from code.

mod common;

use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tempfile::TempDir;
use wasiverse::tools::{RunningCalls, Tool, Value};
use wasiverse::{Answer, Event, Next, RunOptions, Wasiverse};
use wasiverse::{Error, SessionOptions, Snapshot, TurnOptions};
use wasiverse_catalog::sha256_hex;

use common::front_door;

/// The process has one count of snapshots and one bound on calls left running, so the checks that
/// move either take turns.
static ONE_AT_A_TIME: Mutex<()> = Mutex::new(());

/// A run of the frame program that sends `calls` calls of `wait`, a tool that never returns of
/// its own: the caller answers each one.
fn run_of(wv: &Wasiverse, calls: u32) -> wasiverse::Run {
    let schema = Value::parse(r#"{"type": "object", "properties": {}}"#).unwrap();
    let wait = Tool::new("wait", "Wait.", schema, |_| Ok(Value::Null)).unwrap();
    let mut stdin = String::new();
    for id in 1..=calls {
        stdin.push_str(&format!(
            "{{\"v\":1,\"id\":{id},\"op\":\"call\",\"tool\":\"wait\",\"args\":{{}}}}\n"
        ));
    }
    let program = common::fixture("tool_frames.wat");
    let mut opts = RunOptions::default();
    opts.tools = vec![wait];
    opts.stdin = stdin.into_bytes();
    wv.start_wasm(&program, &["frames"], opts).unwrap()
}

/// Step `run` to its end, answering each tool call as timed out and left running, as a caller
/// that stopped waiting on it does. Returns the calls handed out and what the program printed.
fn leave_each_call_running(mut run: wasiverse::Run) -> (u32, String) {
    let mut handed_out = 0;
    loop {
        match run.step().unwrap() {
            Next::Done(done) => return (handed_out, String::from_utf8(done.stdout).unwrap()),
            Next::Event(Event::Tool { .. }) => {
                handed_out += 1;
                run.answer(Answer::Timeout).unwrap();
            }
            Next::Event(_) => {}
        }
    }
}

#[test]
fn a_process_with_sixty_four_calls_left_running_refuses_the_next_until_one_ends() {
    let _turn = ONE_AT_A_TIME.lock().unwrap_or_else(|e| e.into_inner());
    let wv = front_door();
    // Sixteen runs leave four calls each running: each run's own bound is reached, and so is the
    // process's.
    let mut held: Vec<RunningCalls> = Vec::new();
    for _ in 0..16 {
        let run = run_of(&wv, 4);
        held.push(run.running_calls());
        assert_eq!(leave_each_call_running(run).0, 4);
    }
    assert_eq!(wv.stats().tool_calls_left_running, 64);
    // The next run's call is refused before it is handed out, in the process's words.
    let (handed_out, said) = leave_each_call_running(run_of(&wv, 1));
    assert_eq!(handed_out, 0);
    assert_eq!(
        said.trim_end(),
        r#"{"v":1,"id":1,"ok":false,"error":{"kind":"timeout","message":"wait timed out: 64 earlier tool calls are still running in this process"}}"#
    );
    // One call that ends makes room for one more.
    held[0].ended();
    assert_eq!(wv.stats().tool_calls_left_running, 63);
    let run = run_of(&wv, 1);
    let one_more = run.running_calls();
    assert_eq!(leave_each_call_running(run).0, 1);
    assert_eq!(wv.stats().tool_calls_left_running, 64);
    // A count nothing holds any more leaves the process's count with it, though its caller
    // never said its call ended.
    drop(one_more);
    assert_eq!(wv.stats().tool_calls_left_running, 63);
    // Every call left running ends: none is counted, and a run's calls are handed out again.
    for calls in &held {
        while calls.count() > 0 {
            calls.ended();
        }
    }
    assert_eq!(wv.stats().tool_calls_left_running, 0);
    let run = run_of(&wv, 2);
    let two = run.running_calls();
    assert_eq!(leave_each_call_running(run).0, 2);
    assert_eq!(wv.stats().tool_calls_left_running, 2);
    two.ended();
    two.ended();
    assert_eq!(wv.stats().tool_calls_left_running, 0);
}

/// A tool's function reads the count while it runs, in a run with a timeout, whose calls have a
/// thread of their own, and in one with nothing to bound it.
#[test]
fn a_tool_call_is_counted_while_it_runs() {
    let _turn = ONE_AT_A_TIME.lock().unwrap_or_else(|e| e.into_inner());
    for timeout in [Some(Duration::from_secs(60)), None] {
        let wv = front_door();
        let seen = Arc::new(AtomicU64::new(0));
        let (reader, during) = (front_door(), Arc::clone(&seen));
        let schema = Value::parse(r#"{"type": "object", "properties": {}}"#).unwrap();
        let count = Tool::new("count", "Count.", schema, move |_| {
            during.store(reader.stats().tool_threads_running, Ordering::SeqCst);
            Ok(Value::Null)
        });
        let mut opts = RunOptions::default();
        opts.tools = vec![count.unwrap()];
        opts.timeout = timeout;
        opts.stdin =
            b"{\"v\":1,\"id\":1,\"op\":\"call\",\"tool\":\"count\",\"args\":{}}\n".to_vec();
        let program = common::fixture("tool_frames.wat");
        let done = wv.run_wasm(&program, &["frames"], opts).unwrap();
        let said = String::from_utf8_lossy(&done.stdout);
        assert_eq!(seen.load(Ordering::SeqCst), 1, "{timeout:?}: {said}");
        // The call's own thread answers, and ends a moment after.
        let late = Instant::now() + Duration::from_secs(10);
        while wv.stats().tool_threads_running != 0 {
            assert!(Instant::now() < late, "{timeout:?}: the count never fell");
            std::thread::yield_now();
        }
    }
}

/// A front door whose one program, `life`, has sessions and snapshots.
fn life_door(store: &Path) -> Wasiverse {
    let wasm = common::node_fixture("session_life.wat");
    common::install(store, "life", &wasm);
    let flags = "tools = true\nsessions = true\nsnapshots = true";
    let program = common::program_toml("life", flags, "reactor", &wasm);
    common::catalog_door(store, &[program])
}

fn too_large(err: Error, words: &str) {
    assert_eq!(err.code(), "INVALID", "{err:?}");
    assert!(
        matches!(&err, Error::Invalid { message } if message == words),
        "{err:?}"
    );
}

#[test]
fn a_snapshot_over_a_limit_is_refused_as_invalid_not_as_a_mismatch() {
    let _turn = ONE_AT_A_TIME.lock().unwrap_or_else(|e| e.into_inner());
    let store = TempDir::new().unwrap();
    let wv = life_door(store.path());
    let made = wv
        .make_snapshot("life", "x", SessionOptions::default())
        .unwrap();
    let size = made.memory().len();
    let limit = size - 1;

    let mut start = SessionOptions::default();
    start.max_memory_bytes = Some(limit);
    start.snapshot = Some(made.clone());
    let over = wv.open_session("life", start).err().unwrap();
    too_large(
        over,
        &format!("snapshot memory size {size} exceeds the memory limit {limit}"),
    );

    let saved = TempDir::new().unwrap();
    let path = saved.path().join("life.wpsnap");
    made.save(&path).unwrap();
    let refused = Snapshot::load_with_max_bytes(&path, Some(limit));
    too_large(
        refused.unwrap_err(),
        &format!("the snapshot declares an invalid memory size of {size} (limit {limit})"),
    );
}

#[test]
fn a_snapshot_made_from_code_records_the_code_for_a_program_other_than_python() {
    let _turn = ONE_AT_A_TIME.lock().unwrap_or_else(|e| e.into_inner());
    let store = TempDir::new().unwrap();
    let wv = life_door(store.path());
    let made = wv
        .make_snapshot("life", "x", SessionOptions::default())
        .unwrap();
    let origin = made.origin();
    assert_eq!(
        (
            origin.program.as_str(),
            origin.made_from.as_str(),
            origin.code.as_str(),
            origin.code_sha256.as_str(),
        ),
        ("life", "code", "x", sha256_hex(b"x").as_str())
    );

    let session = wv.open_session("life", SessionOptions::default()).unwrap();
    session.run("x", TurnOptions::default()).unwrap();
    let image = session.snapshot().unwrap();
    let kept = image.origin();
    assert_eq!(
        (kept.made_from.as_str(), kept.code.as_str()),
        ("session", "")
    );
}

#[test]
fn snapshots_made_counts_each_snapshot_made_once_and_never_a_save_a_load_or_a_check() {
    let _turn = ONE_AT_A_TIME.lock().unwrap_or_else(|e| e.into_inner());
    let store = TempDir::new().unwrap();
    let wv = life_door(store.path());
    let before = wv.stats().snapshots_made;
    let made = wv
        .make_snapshot("life", "x", SessionOptions::default())
        .unwrap();
    assert_eq!(wv.stats().snapshots_made, before + 1);

    let session = wv.open_session("life", SessionOptions::default()).unwrap();
    session.run("x", TurnOptions::default()).unwrap();
    let kept = session.snapshot().unwrap();
    assert_eq!(wv.stats().snapshots_made, before + 2);

    let saved = TempDir::new().unwrap();
    let path = saved.path().join("life.wpsnap");
    made.save(&path).unwrap();
    let loaded = Snapshot::load(&path).unwrap();
    wv.check_snapshot(&loaded).unwrap();
    let copy = kept.clone();
    assert_eq!(copy.origin(), kept.origin());
    assert_eq!(loaded.origin(), made.origin());
    assert_eq!(wv.stats().snapshots_made, before + 2);
}
