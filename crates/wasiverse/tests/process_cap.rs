#![forbid(unsafe_code)]
//! The process's bound on the tool calls it leaves running, across every run. It is a check of
//! its own, in a process of its own, since the count it reads is the whole process's.

use std::path::PathBuf;
use wasiverse::tools::{RunningCalls, Tool, Value};
use wasiverse::{Answer, Event, Next, RunOptions, Wasiverse};
use wasiverse::{Cache, WasiverseOptions};

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
}

fn front_door() -> Wasiverse {
    let store = tempfile::TempDir::new().unwrap();
    Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.path().to_path_buf());
        o.cache = Cache::Off;
        o
    })
    .unwrap()
}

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
    let program =
        wat::parse_file(repo_root().join("conformance/fixtures/tool_frames.wat")).unwrap();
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
