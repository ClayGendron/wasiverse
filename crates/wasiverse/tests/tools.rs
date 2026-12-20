#![forbid(unsafe_code)]
//! Tools at the front door, on the conformance suite's frame program: it sends each line of its
//! stdin as one tool frame and prints each answer on a line. The answers' bytes are checked
//! against Python's own in the conformance suite; these checks hold what the suite cannot see:
//! a run stepped by hand, the gate and the tool as events, a call answered past its time limit or
//! the run's deadline, a cancelled call, and the options refused before anything starts.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use wasiverse::tools::{Gate, Tool, ToolRecord, Value};
use wasiverse::{
    Answer, CancelHandle, Error, Event, Next, OnHostCall, OnOutput, RunOptions, Wasiverse,
};
use wasiverse::{Cache, WasiverseOptions};

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
}

fn frames_program() -> Vec<u8> {
    wat::parse_file(repo_root().join("conformance/fixtures/tool_frames.wat")).unwrap()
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

fn object_schema(props: &str, required: &str) -> Value {
    Value::parse(&format!(
        r#"{{"type": "object", "properties": {{{props}}}, "required": [{required}]}}"#
    ))
    .unwrap()
}

fn echo() -> Tool {
    let schema = object_schema(r#""text": {"type": "string"}"#, r#""text""#);
    Tool::new("echo", "Say the text back.", schema, |args| {
        Ok(args.get("text").cloned().unwrap_or(Value::Null))
    })
    .unwrap()
}

/// A tool that waits until `release` is sent to or dropped, with a time limit.
fn stuck(limit: Option<Duration>) -> (Tool, mpsc::Sender<()>) {
    let (release, wait) = mpsc::channel::<()>();
    let wait = Mutex::new(wait);
    let mut b = Tool::builder("stuck", "Wait.", object_schema("", ""), move |_| {
        let _ = wait.lock().unwrap().recv();
        Ok(Value::Null)
    });
    if let Some(limit) = limit {
        b = b.timeout(limit);
    }
    (b.build().unwrap(), release)
}

fn frames(lines: &[&str]) -> Vec<u8> {
    let mut out = lines.join("\n").into_bytes();
    out.push(b'\n');
    out
}

fn call(id: u32, tool: &str, args: &str) -> String {
    format!(r#"{{"v":1,"id":{id},"op":"call","tool":"{tool}","args":{args}}}"#)
}

fn answers(stdout: &[u8]) -> Vec<String> {
    String::from_utf8(stdout.to_vec())
        .unwrap()
        .lines()
        .map(str::to_string)
        .collect()
}

fn outcomes(record: &ToolRecord) -> Vec<(u64, &str, Option<&str>, bool)> {
    record
        .outcomes
        .iter()
        .map(|o| (o.seq, o.outcome.as_str(), o.message.as_deref(), o.abandoned))
        .collect()
}

#[test]
fn a_stepped_run_hands_out_the_gate_then_the_tool_and_records_each_frame() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.gate = Some(Gate::new(|_| Ok(true)));
    opts.stdin = frames(&[&call(1, "echo", r#"{"text":"hi"}"#), &call(2, "echo", "{}")]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let mut seen = Vec::new();
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Gate { call, .. }) => {
                seen.push(format!("gate {} {}", call.seq, call.tool.name()));
                run.answer(Answer::Gate(Ok(true))).unwrap();
            }
            Next::Event(Event::Tool { call, .. }) => {
                seen.push(format!(
                    "tool {} {:?}",
                    call.seq,
                    call.arguments.get("text")
                ));
                run.answer(Answer::Tool(Ok(Value::from("back")))).unwrap();
            }
            Next::Event(Event::Output(_)) => {}
            Next::Event(other) => panic!("unexpected event {other:?}"),
        }
    };
    assert_eq!(
        seen,
        ["gate 1 echo", r#"tool 1 Some(String("hi"))"#],
        "a call with bad arguments reaches neither the gate nor the tool"
    );
    assert_eq!(
        answers(&done.stdout),
        [
            r#"{"v":1,"id":1,"ok":true,"value":"back"}"#,
            r#"{"v":1,"id":2,"ok":false,"error":{"kind":"invalid_arguments","message":"echo: the arguments: missing the required argument 'text'"}}"#,
        ]
    );
    let record = done.tools.expect("a run with tools keeps a record");
    assert_eq!(
        (record.requests, record.unlisted, record.abandoned),
        (2, 0, 0)
    );
    assert_eq!(
        record.outcomes[0].request_bytes,
        call(1, "echo", r#"{"text":"hi"}"#).len()
    );
}

#[test]
fn a_call_answered_by_hand_with_timeout_or_cancelled_is_recorded_as_left_running() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.stdin = frames(&[
        &call(1, "echo", r#"{"text":"a"}"#),
        &call(2, "echo", r#"{"text":"b"}"#),
    ]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let mut answers_given = vec![Answer::Timeout, Answer::Cancelled].into_iter();
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Tool { .. }) => run.answer(answers_given.next().unwrap()).unwrap(),
            Next::Event(_) => {}
        }
    };
    assert_eq!(
        answers(&done.stdout),
        [
            r#"{"v":1,"id":1,"ok":false,"error":{"kind":"timeout","message":"echo timed out"}}"#,
            r#"{"v":1,"id":2,"ok":false,"error":{"kind":"cancelled","message":"echo was cancelled"}}"#,
        ]
    );
    let record = done.tools.unwrap();
    assert_eq!(record.abandoned, 2);
    assert_eq!(
        outcomes(&record),
        [
            (1, "timeout", Some("echo timed out"), true),
            (2, "cancelled", Some("echo was cancelled"), true),
        ]
    );
}

#[test]
fn a_call_ended_by_hand_keeps_the_callers_kind_message_and_fault() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.stdin = frames(&[
        &call(1, "echo", r#"{"text":"a"}"#),
        &call(2, "echo", r#"{"text":"b"}"#),
    ]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let mut answers_given = vec![
        Answer::Ended {
            kind: "denied".into(),
            message: "echo was refused".into(),
            fault: Some("ValueError: no".into()),
            abandoned: false,
        },
        Answer::Ended {
            kind: "timeout".into(),
            message: "echo timed out after 0.1 s".into(),
            fault: None,
            abandoned: true,
        },
    ]
    .into_iter();
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Tool { .. }) => run.answer(answers_given.next().unwrap()).unwrap(),
            Next::Event(_) => {}
        }
    };
    assert_eq!(
        answers(&done.stdout),
        [
            r#"{"v":1,"id":1,"ok":false,"error":{"kind":"denied","message":"echo was refused"}}"#,
            r#"{"v":1,"id":2,"ok":false,"error":{"kind":"timeout","message":"echo timed out after 0.1 s"}}"#,
        ]
    );
    let record = done.tools.unwrap();
    assert_eq!(record.abandoned, 1);
    assert_eq!(record.outcomes[0].fault.as_deref(), Some("ValueError: no"));
    assert_eq!(
        outcomes(&record),
        [
            (1, "denied", Some("echo was refused"), false),
            (2, "timeout", Some("echo timed out after 0.1 s"), true),
        ]
    );
}

#[test]
fn an_answer_of_the_wrong_kind_is_refused_and_the_call_still_waits() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.stdin = frames(&[&call(1, "echo", r#"{"text":"a"}"#)]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Tool { .. }) => {
                assert!(run.answer(Answer::Gate(Ok(true))).is_err());
                assert!(run.answer(Answer::HostCall(None)).is_err());
                run.answer(Answer::Tool(Ok(Value::Int(5)))).unwrap();
            }
            Next::Event(_) => {}
        }
    };
    assert_eq!(
        answers(&done.stdout),
        [r#"{"v":1,"id":1,"ok":true,"value":5}"#]
    );
}

#[test]
fn a_blocking_run_answers_a_call_past_its_tools_time_limit_and_leaves_it_running() {
    let wv = front_door();
    let (slow, release) = stuck(Some(Duration::from_millis(20)));
    let mut opts = RunOptions::default();
    opts.tools = vec![slow, echo()];
    opts.stdin = frames(&[
        &call(1, "stuck", "{}"),
        &call(2, "echo", r#"{"text":"on"}"#),
    ]);
    let done = wv.run_wasm(&frames_program(), &["frames"], opts).unwrap();
    drop(release);
    assert_eq!(
        answers(&done.stdout),
        [
            r#"{"v":1,"id":1,"ok":false,"error":{"kind":"timeout","message":"stuck timed out after 0.02 s"}}"#,
            r#"{"v":1,"id":2,"ok":true,"value":"on"}"#,
        ]
    );
    assert_eq!(done.tools.unwrap().abandoned, 1);
}

#[test]
fn a_run_with_four_calls_left_running_refuses_the_next_without_starting_it() {
    let wv = front_door();
    let (slow, release) = stuck(Some(Duration::from_millis(10)));
    let lines: Vec<String> = (1..=5).map(|i| call(i, "stuck", "{}")).collect();
    let lines: Vec<&str> = lines.iter().map(String::as_str).collect();
    let mut opts = RunOptions::default();
    opts.tools = vec![slow];
    opts.stdin = frames(&lines);
    let done = wv.run_wasm(&frames_program(), &["frames"], opts).unwrap();
    drop(release);
    let record = done.tools.unwrap();
    assert_eq!(record.abandoned, 4);
    assert_eq!(
        outcomes(&record)[4],
        (
            5,
            "timeout",
            Some("stuck timed out: 4 earlier tool calls are still running"),
            false
        )
    );
}

#[test]
fn a_slow_call_is_answered_at_the_runs_deadline() {
    let wv = front_door();
    let (slow, release) = stuck(None);
    let mut opts = RunOptions::default();
    opts.tools = vec![slow];
    opts.timeout = Some(Duration::from_millis(300));
    opts.stdin = frames(&[&call(1, "stuck", "{}")]);
    let done = wv.run_wasm(&frames_program(), &["frames"], opts);
    drop(release);
    let done = done.unwrap();
    let record = done.tools.unwrap();
    assert_eq!(
        outcomes(&record),
        [(
            1,
            "timeout",
            Some("stuck timed out at the run's timeout"),
            true
        )]
    );
}

#[test]
fn a_stepped_run_cancelled_while_its_call_waits_records_the_call_cancelled() {
    let wv = front_door();
    let cancel = CancelHandle::new();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.cancel = Some(cancel.clone());
    opts.stdin = frames(&[&call(1, "echo", r#"{"text":"a"}"#)]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Tool { .. }) => {
                cancel.cancel();
                run.answer(Answer::Cancelled).unwrap();
            }
            Next::Event(_) => {}
        }
    };
    assert!(
        done.stopped.is_some(),
        "a cancelled run is stopped: {:?}",
        done.stopped
    );
    let record = done.tools.unwrap();
    assert_eq!(
        outcomes(&record),
        [(1, "cancelled", Some("echo was cancelled"), true)]
    );
}

#[test]
fn a_blocking_runs_cancel_reaches_a_tool_that_waits() {
    let wv = front_door();
    let cancel = CancelHandle::new();
    let by_the_tool = cancel.clone();
    let (release, wait) = mpsc::channel::<()>();
    let wait = Mutex::new(wait);
    let waits = Tool::new(
        "waits",
        "Cancel, then wait.",
        object_schema("", ""),
        move |_| {
            by_the_tool.cancel();
            let _ = wait.lock().unwrap().recv();
            Ok(Value::Null)
        },
    )
    .unwrap();
    let seen = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&seen);
    let mut opts = RunOptions::default();
    opts.tools = vec![waits];
    opts.cancel = Some(cancel);
    opts.stdin = frames(&[&call(1, "waits", "{}")]);
    opts.on_output = Some(OnOutput::new(move |chunk| {
        sink.lock().unwrap().extend_from_slice(&chunk.data)
    }));
    let done = wv.run_wasm(&frames_program(), &["frames"], opts);
    drop(release);
    let done = done.expect("a cancelled run ends with what it wrote");
    assert!(
        done.stopped.is_some(),
        "a cancelled run is stopped: {:?}",
        done.stopped
    );
    let record = done.tools.unwrap();
    assert_eq!(
        outcomes(&record),
        [(1, "cancelled", Some("waits was cancelled"), true)]
    );
    let _ = seen;
}

#[test]
fn tools_options_are_checked_before_anything_starts() {
    let wv = front_door();
    let program = frames_program();
    let refused = |opts: RunOptions| match wv.run_wasm(&program, &["frames"], opts) {
        Err(Error::Invalid { message }) => message,
        other => panic!("expected a refusal, got {other:?}"),
    };
    let mut with_host = RunOptions::default();
    with_host.tools = vec![echo()];
    with_host.on_host_call = Some(OnHostCall::new(|_| None));
    assert_eq!(
        refused(with_host),
        "tools and on_host_call cannot be passed together"
    );
    let mut gate_alone = RunOptions::default();
    gate_alone.gate = Some(Gate::new(|_| Ok(true)));
    assert_eq!(refused(gate_alone), "gate requires tools");
    let mut twice = RunOptions::default();
    twice.tools = vec![echo(), echo()];
    assert_eq!(refused(twice), "tools[1]: duplicate tool name 'echo'");
}

#[test]
fn a_tool_is_vetted_when_it_is_made() {
    let any = || object_schema("", "");
    let named = |name: &str| match Tool::new(name, "", any(), |_| Ok(Value::Null)) {
        Err(Error::Invalid { message }) => message,
        Ok(_) => "made".into(),
        Err(e) => panic!("{e}"),
    };
    assert_eq!(named("lookup_2"), "made");
    for bad in ["2go", "with-dash", "class", ""] {
        assert_eq!(
            named(bad),
            format!(
                "the tool name '{bad}' must be a letter, then up to 63 letters, digits or \
                 underscores, and not a keyword"
            )
        );
    }
    let zero = Tool::builder("z", "", any(), |_| Ok(Value::Null))
        .timeout(Duration::ZERO)
        .build();
    assert!(
        matches!(zero, Err(Error::Invalid { message }) if message == "z: timeout must be above 0, or None")
    );
    let not_object = Tool::new(
        "t",
        "",
        Value::parse(r#"{"type": "string"}"#).unwrap(),
        |_| Ok(Value::Null),
    );
    assert!(not_object.is_err());
}

#[test]
fn an_output_callback_that_panics_gets_no_more_output_and_the_run_goes_on() {
    let wv = front_door();
    let two_frames = frames(&[
        &call(1, "echo", r#"{"text":"a"}"#),
        &call(2, "echo", r#"{"text":"b"}"#),
    ]);
    let chunks = Arc::new(Mutex::new(0));
    let counted = Arc::clone(&chunks);
    let mut quiet = RunOptions::default();
    quiet.tools = vec![echo()];
    quiet.stdin = two_frames.clone();
    quiet.on_output = Some(OnOutput::new(move |_| *counted.lock().unwrap() += 1));
    wv.run_wasm(&frames_program(), &["frames"], quiet).unwrap();
    assert!(
        *chunks.lock().unwrap() > 1,
        "the program writes in more than one chunk"
    );
    let calls = Arc::new(Mutex::new(0));
    let counted = Arc::clone(&calls);
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.stdin = frames(&[
        &call(1, "echo", r#"{"text":"a"}"#),
        &call(2, "echo", r#"{"text":"b"}"#),
    ]);
    opts.on_output = Some(OnOutput::new(move |_| {
        *counted.lock().unwrap() += 1;
        panic!("the callback fails");
    }));
    let done = wv.run_wasm(&frames_program(), &["frames"], opts).unwrap();
    assert_eq!(*calls.lock().unwrap(), 1);
    assert_eq!(answers(&done.stdout).len(), 2);
}

#[test]
fn no_tools_means_no_tool_protocol() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = Vec::new();
    opts.stdin = frames(&[r#"{"v":1,"id":1,"op":"list"}"#]);
    // An empty list is no list: the module that asks for the tool door is refused before it
    // starts, as it is with no tools given at all.
    let refused = wv
        .run_wasm(&frames_program(), &["frames"], opts)
        .unwrap_err()
        .to_string();
    assert!(
        refused.contains("the host call import is not enabled"),
        "{refused}"
    );
}

/// A program may pass a tool's arguments by position, and binds them in the order its listing
/// gives the schema's properties. A schema written with `serde_json::json!` keeps the order it
/// was written in, through `Tool::new` and `Tool::builder` alike, so `payee` then `account`
/// stays in that order and is not sorted by name.
#[test]
fn a_tools_listing_keeps_its_schemas_properties_in_written_order() {
    let schema = serde_json::json!({
        "type": "object",
        "properties": {
            "payee": {"type": "string"},
            "account": {"type": "string"},
            "amount": {"type": "integer"},
        },
        "required": ["payee", "account", "amount"],
    });
    let made = Tool::new("pay", "Pay a bill.", schema.clone(), |_| Ok(Value::Null)).unwrap();
    let built = Tool::builder("pay_later", "Pay a bill later.", schema, |_| {
        Ok(Value::Null)
    })
    .timeout(Duration::from_secs(5))
    .build()
    .unwrap();
    let mut opts = RunOptions::default();
    opts.tools = vec![made, built];
    opts.stdin = frames(&[r#"{"v":1,"id":1,"op":"list"}"#]);
    let done = front_door()
        .run_wasm(&frames_program(), &["frames"], opts)
        .unwrap();
    let listing = answers(&done.stdout).concat();
    for tool in ["\"pay\"", "\"pay_later\""] {
        let at = listing
            .find(tool)
            .unwrap_or_else(|| panic!("{tool} in {listing}"));
        let rest = &listing[at..];
        let payee = rest.find("\"payee\"").unwrap();
        let account = rest.find("\"account\"").unwrap();
        let amount = rest.find("\"amount\"").unwrap();
        assert!(payee < account && account < amount, "{tool} in {listing}");
    }
}

/// A tool that panics, with a time limit, so the call runs on a thread of its own.
fn panicking() -> Tool {
    Tool::builder("boom", "Panic.", object_schema("", ""), |_| {
        panic!("a secret the program must not read")
    })
    .timeout(Duration::from_secs(30))
    .build()
    .unwrap()
}

#[test]
fn a_tool_that_panics_is_answered_as_an_internal_error_at_once_and_holds_no_slot() {
    let wv = front_door();
    let lines: Vec<String> = (1..=6).map(|i| call(i, "boom", "{}")).collect();
    let lines: Vec<&str> = lines.iter().map(String::as_str).collect();
    let mut opts = RunOptions::default();
    opts.tools = vec![panicking()];
    opts.stdin = frames(&lines);
    let done = wv.run_wasm(&frames_program(), &["frames"], opts).unwrap();
    let said = answers(&done.stdout);
    assert_eq!(said.len(), 6);
    for line in &said {
        assert!(
            line.ends_with(r#""kind":"tool_error","message":"boom failed (internal error)"}}"#),
            "{line}"
        );
        assert!(
            !line.contains("secret"),
            "a panic's text never reaches the program: {line}"
        );
    }
    let record = done.tools.unwrap();
    assert_eq!(record.abandoned, 0, "a panicked call holds no slot");
    assert!(record.outcomes.iter().all(|o| !o.abandoned));
}

#[test]
fn a_gate_that_panics_refuses_the_call() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.gate = Some(Gate::new(|_| panic!("gate bug")));
    opts.stdin = frames(&[&call(1, "echo", r#"{"text":"a"}"#)]);
    let done = wv.run_wasm(&frames_program(), &["frames"], opts).unwrap();
    assert_eq!(
        answers(&done.stdout),
        [r#"{"v":1,"id":1,"ok":false,"error":{"kind":"denied","message":"echo was refused"}}"#]
    );
}

#[test]
fn a_blocking_runs_gate_is_answered_at_the_runs_deadline() {
    let wv = front_door();
    let (release, wait) = mpsc::channel::<()>();
    let wait = Mutex::new(wait);
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.gate = Some(Gate::new(move |_| {
        let _ = wait.lock().unwrap().recv();
        Ok(true)
    }));
    opts.timeout = Some(Duration::from_millis(300));
    opts.stdin = frames(&[&call(1, "echo", r#"{"text":"a"}"#)]);
    let done = wv.run_wasm(&frames_program(), &["frames"], opts);
    drop(release);
    let record = done.unwrap().tools.unwrap();
    assert_eq!(
        outcomes(&record),
        [(
            1,
            "timeout",
            Some("echo timed out at the run's timeout"),
            true
        )]
    );
}

/// A run stepped by hand that leaves four calls running is refused its next call at once, with
/// no event, until the caller says one of them ended.
#[test]
fn a_stepped_run_with_four_calls_left_running_refuses_the_next_until_one_ends() {
    let wv = front_door();
    let lines: Vec<String> = (1..=6)
        .map(|i| call(i, "echo", r#"{"text":"a"}"#))
        .collect();
    let lines: Vec<&str> = lines.iter().map(String::as_str).collect();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.on_output = Some(OnOutput::new(|_| {}));
    opts.stdin = frames(&lines);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let running = run.running_calls();
    let (mut tools_seen, mut lines_out) = (Vec::new(), 0);
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Tool { call, .. }) => {
                tools_seen.push(call.seq);
                let answer = if call.seq <= 4 {
                    Answer::Timeout
                } else {
                    Answer::Tool(Ok(Value::from("on")))
                };
                run.answer(answer).unwrap();
            }
            Next::Event(Event::Output(chunk)) => {
                lines_out += chunk.data.iter().filter(|b| **b == b'\n').count();
                if lines_out == 5 && chunk.data.contains(&b'\n') {
                    assert_eq!(running.count(), 4);
                    running.ended();
                }
            }
            Next::Event(_) => {}
        }
    };
    assert_eq!(tools_seen, [1, 2, 3, 4, 6]);
    let said = answers(&done.stdout);
    assert_eq!(
        said[4],
        r#"{"v":1,"id":5,"ok":false,"error":{"kind":"timeout","message":"echo timed out: 4 earlier tool calls are still running"}}"#
    );
    assert_eq!(said[5], r#"{"v":1,"id":6,"ok":true,"value":"on"}"#);
    assert_eq!(running.count(), 3);
}

/// A tool `move` with the time limit `limit` that counts the times it runs.
fn counted(limit: Duration) -> (Tool, Arc<AtomicUsize>) {
    let ran = Arc::new(AtomicUsize::new(0));
    let seen = Arc::clone(&ran);
    let tool = Tool::builder("move", "Move.", object_schema("", ""), move |_| {
        seen.fetch_add(1, Ordering::SeqCst);
        Ok(Value::Null)
    })
    .timeout(limit)
    .build()
    .unwrap();
    (tool, ran)
}

/// A gate that holds a call until the tool's time is spent is answered as the tool would be: the
/// call timed out after the tool's limit and was left running. Allowed late, it runs no tool.
#[test]
fn a_blocking_runs_gate_is_answered_at_its_tools_time_limit_and_runs_no_tool() {
    let wv = front_door();
    let (tool, ran) = counted(Duration::from_millis(20));
    let (release, wait) = mpsc::channel::<()>();
    let (allowed, allowed_seen) = mpsc::channel::<()>();
    let wait = Mutex::new(wait);
    let allowed = Mutex::new(allowed);
    let mut opts = RunOptions::default();
    opts.tools = vec![tool];
    opts.gate = Some(Gate::new(move |_| {
        let _ = wait.lock().unwrap().recv();
        let _ = allowed.lock().unwrap().send(());
        Ok(true)
    }));
    opts.timeout = Some(Duration::from_secs(30));
    opts.stdin = frames(&[&call(1, "move", "{}")]);
    let done = wv.run_wasm(&frames_program(), &["frames"], opts);
    drop(release);
    let record = done.unwrap().tools.unwrap();
    assert_eq!(
        outcomes(&record),
        [(1, "timeout", Some("move timed out after 0.02 s"), true)]
    );
    allowed_seen
        .recv_timeout(Duration::from_secs(30))
        .expect("the gate returns once released");
    assert_eq!(ran.load(Ordering::SeqCst), 0);
}

/// A stepped run's gate that allows once the tool's time is spent: no tool event is handed out,
/// and the call is answered as timed out, with nothing left running.
#[test]
fn a_stepped_runs_gate_that_allows_after_its_tools_time_runs_no_tool() {
    let wv = front_door();
    let (tool, ran) = counted(Duration::from_millis(1));
    let mut opts = RunOptions::default();
    opts.tools = vec![tool];
    opts.gate = Some(Gate::new(|_| Ok(true)));
    opts.stdin = frames(&[&call(1, "move", "{}")]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let mut events = Vec::new();
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Gate { .. }) => {
                events.push("gate");
                // Wait out the tool's time, as a caller whose gate is slow would.
                while run.wait_limit().is_some_and(|left| !left.is_zero()) {
                    std::thread::yield_now();
                }
                run.answer(Answer::Gate(Ok(true))).unwrap();
            }
            Next::Event(Event::Tool { .. }) => {
                events.push("tool");
                run.answer(Answer::Tool(Ok(Value::Null))).unwrap();
            }
            Next::Event(_) => {}
        }
    };
    assert_eq!(events, ["gate"]);
    assert_eq!(ran.load(Ordering::SeqCst), 0);
    assert_eq!(
        outcomes(&done.tools.unwrap()),
        [(1, "timeout", Some("move timed out after 0.001 s"), false)]
    );
    assert_eq!(run.running_calls().count(), 0);
}

/// How long the caller may wait on the call it was handed: what is left of the tool's own limit,
/// which the gate and the tool share from the call's start, or the run's deadline less a margin,
/// whichever is sooner.
#[test]
fn a_stepped_run_says_how_long_its_caller_may_wait_on_a_call() {
    let wv = front_door();
    let (slow, _release) = stuck(Some(Duration::from_secs(5)));
    let mut opts = RunOptions::default();
    opts.tools = vec![slow];
    opts.gate = Some(Gate::new(|_| Ok(true)));
    opts.timeout = Some(Duration::from_secs(60));
    opts.stdin = frames(&[&call(1, "stuck", "{}")]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let mut limits = Vec::new();
    loop {
        match run.step().unwrap() {
            Next::Done(_) => break,
            Next::Event(Event::Gate { .. }) => {
                limits.push(run.wait_limit());
                run.answer(Answer::Gate(Ok(true))).unwrap();
            }
            Next::Event(Event::Tool { .. }) => {
                limits.push(run.wait_limit());
                run.answer(Answer::Tool(Ok(Value::Null))).unwrap();
            }
            Next::Event(_) => {}
        }
    }
    let (gate, tool) = (limits[0].unwrap(), limits[1].unwrap());
    assert!(
        gate > Duration::from_secs(4) && gate <= Duration::from_secs(5),
        "{gate:?}"
    );
    assert!(tool > Duration::from_secs(4) && tool <= gate, "{tool:?}");
}

#[test]
fn a_call_ended_by_hand_takes_only_the_protocols_kinds() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.stdin = frames(&[&call(1, "echo", r#"{"text":"a"}"#)]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    loop {
        match run.step().unwrap() {
            Next::Done(_) => break,
            Next::Event(Event::Tool { .. }) => {
                let ended = |kind: &str| Answer::Ended {
                    kind: kind.into(),
                    message: "m".into(),
                    fault: None,
                    abandoned: false,
                };
                assert!(run.answer(ended("ok\",\"x")).is_err());
                run.answer(ended("tool_error")).unwrap();
            }
            Next::Event(_) => {}
        }
    }
}

/// Once the gate allows a call, the tool's event waits to be handed out by the next step; an
/// answer before that step is refused, and counts no call as left running.
#[test]
fn an_answer_before_the_allowed_tool_is_handed_out_is_refused() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.tools = vec![echo()];
    opts.gate = Some(Gate::new(|_| Ok(true)));
    opts.stdin = frames(&[&call(1, "echo", r#"{"text":"hi"}"#)]);
    let mut run = wv.start_wasm(&frames_program(), &["frames"], opts).unwrap();
    let mut tools_seen = 0;
    let done = loop {
        match run.step().unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::Gate { .. }) => {
                run.answer(Answer::Gate(Ok(true))).unwrap();
                assert!(run.answer(Answer::Timeout).is_err());
                assert_eq!(run.running_calls().count(), 0);
            }
            Next::Event(Event::Tool { .. }) => {
                tools_seen += 1;
                run.answer(Answer::Tool(Ok(Value::Int(5)))).unwrap();
            }
            Next::Event(_) => {}
        }
    };
    assert_eq!(tools_seen, 1);
    assert_eq!(
        answers(&done.stdout),
        [r#"{"v":1,"id":1,"ok":true,"value":5}"#]
    );
}
