#![forbid(unsafe_code)]
//! A session's life at the front door: what each call answers in each phase, with its error and
//! its words, and a close from another thread or from the caller's own code. Every phase is
//! reached by events the test controls (a caller's function that waits on a channel, a turn that
//! sleeps until it is cancelled), never by a duration; each wait has a backstop that fails the
//! test by name.

use std::path::Path;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use tempfile::TempDir;
use wasiverse::{
    Answer, Cache, Error, Event, Next, OnHostCall, OnOutput, Session, SessionOptions, TurnOptions,
    Wasiverse, WasiverseOptions,
};
use wasiverse::{SessionEnd, ShutdownOutcome};
use wasiverse_catalog::sha256_hex;

/// The session program the checks of a session's life share, in Rust and Node: its turn `d`
/// sends the rest of its code through the host door, `s` sleeps until the turn is cancelled,
/// `q` quits, and any other code is written back; its `shutdown` sends `bye` through the door.
fn life() -> Vec<u8> {
    let root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    wat::parse_file(root.join("crates/wasiverse-node/test/fixtures/session_life.wat")).unwrap()
}

/// How long a test waits for an event before it fails: a bound that fails the test by name,
/// never a duration the result depends on.
const BACKSTOP: Duration = Duration::from_secs(60);

const TURN_RUNNING: &str = "a turn is already running in this session";
const STEP_IN_FLIGHT: &str = "a step is in flight; wait for it";
const NO_TURN: &str = "no turn is running in this session";

/// A front door whose one program, `life`, has sessions, snapshots, and the host door.
fn front_door(store: &Path) -> Wasiverse {
    let wasm = life();
    let toml = format!(
        r#"schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "life"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "life 1.0"
tools = true
sessions = true
snapshots = true

[[programs.files]]
role = "reactor"
asset_name = "life.wasm"
local_path = "life/life.wasm"
size_bytes = {size}
sha256 = "{sha}"
"#,
        size = wasm.len(),
        sha = sha256_hex(&wasm),
    );
    let dir = store.join("v0.1.0").join("life");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("life.wasm"), &wasm).unwrap();
    Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.to_path_buf());
        o.catalog = Some(wasiverse::Catalog::from_toml_str(&toml).unwrap());
        o.cache = Cache::Off;
        o
    })
    .unwrap()
}

/// A host function the test holds: each call is told on `entered` with its bytes, and the
/// function returns only once the test sends on its release, or drops it.
struct Held {
    entered: Receiver<Vec<u8>>,
    release: Sender<()>,
}

fn held_host() -> (OnHostCall, Held) {
    let (told, entered) = mpsc::channel();
    let (release, wait) = mpsc::channel::<()>();
    let wait = Mutex::new(wait);
    let host = OnHostCall::new(move |request: &[u8]| {
        let _ = told.send(request.to_vec());
        let _ = wait.lock().unwrap().recv();
        Some(b"ok".to_vec())
    });
    (host, Held { entered, release })
}

/// A mount the program sees as `/m`, its only folder, served by a function of the test's.
struct Served<F>(F);

impl<F> wasiverse::HandleFileProvider for Served<F>
where
    F: Fn(wasiverse::FsRequest) -> Result<wasiverse::FsReply, wasiverse::FsError> + Send + Sync,
{
    fn serve(
        &self,
        request: wasiverse::FsRequest,
    ) -> Result<wasiverse::FsReply, wasiverse::FsError> {
        (self.0)(request)
    }
}

fn served(
    serve: impl Fn(wasiverse::FsRequest) -> Result<wasiverse::FsReply, wasiverse::FsError>
    + Send
    + Sync
    + 'static,
) -> Vec<wasiverse::Mount> {
    vec![wasiverse::Mount::writable(
        wasiverse::MountSource::Provider(Arc::new(Served(serve))),
        "/m",
    )]
}

/// A mount the test holds, as [`held_host`] holds a host function: each file call is told with
/// its request, written out, and refused once the test releases it.
fn held_mount() -> (Vec<wasiverse::Mount>, Held) {
    let (told, entered) = mpsc::channel();
    let (release, wait) = mpsc::channel::<()>();
    let (told, wait) = (Mutex::new(told), Mutex::new(wait));
    let mount = served(move |request| {
        let _ = told
            .lock()
            .unwrap()
            .send(format!("{request:?}").into_bytes());
        let _ = wait.lock().unwrap().recv();
        Err(wasiverse::FsError::errno(wasiverse::Errno::Acces))
    });
    (mount, Held { entered, release })
}

impl Held {
    /// Wait for the next call, by its bytes.
    fn next(&self) -> Vec<u8> {
        self.entered
            .recv_timeout(BACKSTOP)
            .expect("the host function was called before the backstop")
    }
}

/// The value `f` returns on another thread, or a failure named `what` at the backstop.
fn at_once<T: Send + 'static>(what: &str, f: impl FnOnce() -> T + Send + 'static) -> T {
    let (send, receive) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = send.send(f());
    });
    receive
        .recv_timeout(BACKSTOP)
        .unwrap_or_else(|_| panic!("{what} waited past the backstop"))
}

fn busy(err: Error, words: &str) {
    assert_eq!(err.code(), "SESSION_BUSY", "{err:?}");
    assert!(
        matches!(&err, Error::SessionBusy { message, .. } if message == words),
        "{err:?}"
    );
    assert_eq!(err.to_string(), words);
}

fn wrong_moment(err: Error, words: &str) {
    assert_eq!(err.code(), "INVALID_STATE", "{err:?}");
    assert!(
        matches!(&err, Error::InvalidState { message } if message == words),
        "{err:?}"
    );
}

fn ended(err: Error, reason: &str) {
    assert!(
        matches!(&err, Error::SessionEnded { reason: r, .. } if r == reason),
        "{err:?}"
    );
}

fn turn() -> TurnOptions {
    TurnOptions::default()
}

/// A session whose turns may ask the host, so a turn stepped by hand parks on the ask.
fn asking() -> SessionOptions {
    {
        let mut o = SessionOptions::default();
        o.on_host_call = Some(OnHostCall::new(|_| None));
        o
    }
}

/// Wait until a step is in flight on another thread: an answer with nothing waiting is refused
/// with no change while the turn is parked, and as busy once the step has the turn.
fn until_stepping(s: &Session) {
    let until = std::time::Instant::now() + BACKSTOP;
    while std::time::Instant::now() < until {
        match s.answer(Answer::HostCall(None)) {
            Err(Error::SessionBusy { .. }) => return,
            Err(Error::InvalidState { .. }) => std::thread::yield_now(),
            other => panic!("an answer probe changed the session: {other:?}"),
        }
    }
    panic!("the step never started before the backstop");
}

#[test]
fn an_open_session_refuses_a_step_an_answer_and_a_snapshot_before_its_first_turn() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("life", SessionOptions::default()).unwrap();
    wrong_moment(s.step().unwrap_err(), NO_TURN);
    wrong_moment(s.answer(Answer::HostCall(None)).unwrap_err(), NO_TURN);
    let err = s.snapshot().unwrap_err();
    assert_eq!(err.code(), "SNAPSHOT_FAILED");
    assert!(
        matches!(&err, Error::SnapshotFailed { reason, message, completed: None, .. }
            if reason == "no turn"
            && message == "a snapshot needs a turn that returned: run a turn first"),
        "{err:?}"
    );
    assert_eq!(
        err.to_string(),
        "snapshot failed (no turn): a snapshot needs a turn that returned: run a turn first"
    );
    assert_eq!(
        (s.ended_reason(), s.shutdown_outcome(), s.wait_limit()),
        (None, None, None)
    );
    assert_eq!(s.running_calls().count(), 0);
    s.run("x", turn()).unwrap();
    s.snapshot().expect("a snapshot after a turn returned");
}

/// A program may be unable to snapshot a session that has not run a turn, whatever the session
/// started from, so the rule is one rule: a session from a snapshot waits for its own first turn
/// too, and is refused in the same words.
#[test]
fn a_session_started_from_a_snapshot_needs_its_own_first_turn_too() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("life", SessionOptions::default()).unwrap();
    s.run("x", turn()).unwrap();
    let image = s.snapshot().unwrap();
    let mut fork = SessionOptions::default();
    fork.snapshot = Some(image);
    let forked = wv.open_session("life", fork).unwrap();
    let err = forked.snapshot().unwrap_err();
    assert_eq!(
        err.to_string(),
        "snapshot failed (no turn): a snapshot needs a turn that returned: run a turn first"
    );
    assert_eq!(forked.ended_reason(), None);
    forked.run("x", turn()).unwrap();
    forked
        .snapshot()
        .expect("a snapshot after the session's own turn returned");
}

#[test]
fn a_parked_turn_refuses_a_second_turn_and_a_snapshot_as_busy() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("life", asking()).unwrap();
    s.run("x", turn()).unwrap();
    s.start("dhello", turn()).unwrap();
    assert!(matches!(
        s.step().unwrap(),
        Next::Event(Event::HostCall { ref request, .. }) if request == b"hello"
    ));
    busy(s.start("x", turn()).unwrap_err(), TURN_RUNNING);
    busy(s.snapshot().unwrap_err(), TURN_RUNNING);
    assert_eq!((s.ended_reason(), s.shutdown_outcome()), (None, None));
    s.answer(Answer::HostCall(Some(b"hi".to_vec()))).unwrap();
    assert!(matches!(s.step().unwrap(), Next::Done(_)));
    wrong_moment(s.step().unwrap_err(), NO_TURN);
}

#[test]
fn an_ended_session_answers_every_call_with_its_reason_and_a_close_does_nothing() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("life", SessionOptions::default()).unwrap();
    s.run("x", turn()).unwrap();
    s.run("q", turn()).unwrap();
    ended(s.start("x", turn()).unwrap_err(), "quit");
    ended(s.step().unwrap_err(), "quit");
    ended(s.answer(Answer::HostCall(None)).unwrap_err(), "quit");
    ended(s.snapshot().unwrap_err(), "quit");
    s.close();
    s.request_close();
    assert_eq!(s.ended_reason(), Some(SessionEnd::Quit));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Finished));
    assert_eq!(s.wait_limit(), None);
}

#[test]
fn a_step_in_flight_refuses_every_call_at_once_and_a_close_waits_for_it() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = Arc::new(wv.open_session("life", SessionOptions::default()).unwrap());
    s.start("sleep", turn()).unwrap();
    let stepper = Arc::clone(&s);
    let stepping = std::thread::spawn(move || stepper.step());
    until_stepping(&s);
    let probe = Arc::clone(&s);
    let answers = at_once("a call during a step", move || {
        (
            probe.start("x", turn()).unwrap_err(),
            probe.step().unwrap_err(),
            probe.snapshot().unwrap_err(),
            probe.ended_reason(),
            probe.shutdown_outcome(),
            probe.wait_limit(),
        )
    });
    busy(answers.0, TURN_RUNNING);
    busy(answers.1, STEP_IN_FLIGHT);
    busy(answers.2, TURN_RUNNING);
    assert_eq!((answers.3, answers.4, answers.5), (None, None, None));
    let closer = Arc::clone(&s);
    at_once("a close during a step", move || closer.close());
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
    let _ = stepping.join().unwrap();
}

#[test]
fn a_close_requested_during_a_step_returns_at_once_and_the_step_ends_the_session() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = Arc::new(wv.open_session("life", SessionOptions::default()).unwrap());
    s.start("sleep", turn()).unwrap();
    let stepper = Arc::clone(&s);
    let stepping = std::thread::spawn(move || stepper.step());
    until_stepping(&s);
    s.request_close();
    let reason = wasiverse::internal::wait_ended(&s, BACKSTOP);
    assert_eq!(reason.as_deref(), Some("closed"));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
    let _ = stepping.join().unwrap();
}

#[test]
fn a_serve_in_flight_refuses_every_call_at_once() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let (host, held) = held_host();
    let mut opts = SessionOptions::default();
    opts.on_host_call = Some(host);
    let s = Arc::new(wv.open_session("life", opts).unwrap());
    let runner = Arc::clone(&s);
    let running = std::thread::spawn(move || runner.run("dwait", turn()));
    assert_eq!(held.next(), b"wait");
    let probe = Arc::clone(&s);
    let answers = at_once("a call during a serve", move || {
        (
            probe.start("x", turn()).unwrap_err(),
            probe.step().unwrap_err(),
            probe.answer(Answer::HostCall(None)).unwrap_err(),
            probe.snapshot().unwrap_err(),
            probe.ended_reason(),
            probe.wait_limit(),
        )
    });
    busy(answers.0, TURN_RUNNING);
    busy(answers.1, STEP_IN_FLIGHT);
    busy(answers.2, STEP_IN_FLIGHT);
    busy(answers.3, TURN_RUNNING);
    assert_eq!((answers.4, answers.5), (None, None));
    held.release.send(()).unwrap();
    running.join().unwrap().unwrap();
    assert_eq!(s.ended_reason(), None);
    let Held { entered, release } = held;
    drop(release);
    // An open session's shutdown runs in this call, and it calls no host function.
    s.request_close();
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
    assert!(entered.try_recv().is_err(), "the shutdown called the host");
}

/// Once a close is asked for, the session takes no call but its own turn's: what it would refuse
/// as busy it refuses as the ended session it is becoming, since no wait would let the call in.
/// So a thread whose parked turn a close from another thread took over, and answered, is told
/// the session ended when it answers, never to wait for the close's step.
#[test]
fn a_call_refused_as_busy_once_a_close_was_asked_for_is_refused_as_ended() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let (host, held) = held_host();
    let mut opts = SessionOptions::default();
    opts.on_host_call = Some(host);
    let s = Arc::new(wv.open_session("life", opts).unwrap());
    let runner = Arc::clone(&s);
    let running = std::thread::spawn(move || runner.run("dwait", turn()));
    assert_eq!(held.next(), b"wait");
    s.request_close();
    let probe = Arc::clone(&s);
    let answers = at_once("a call once a close was asked for", move || {
        (
            probe.start("x", turn()).unwrap_err(),
            probe.step().unwrap_err(),
            probe.answer(Answer::HostCall(None)).unwrap_err(),
            probe.snapshot().unwrap_err(),
        )
    });
    ended(answers.0, "closed");
    ended(answers.1, "closed");
    ended(answers.2, "closed");
    ended(answers.3, "closed");
    held.release.send(()).unwrap();
    let _ = running.join().unwrap();
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
}

#[test]
fn reads_and_calls_answer_at_once_while_a_closes_shutdown_runs_the_callers_code() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let (mounts, held) = held_mount();
    let mut opts = SessionOptions::default();
    opts.mounts = mounts;
    let s = Arc::new(wv.open_session("life", opts).unwrap());
    s.run("x", turn()).unwrap();
    let closer = Arc::clone(&s);
    let closing = std::thread::spawn(move || closer.close());
    let asked = String::from_utf8(held.next()).unwrap();
    assert!(
        asked.contains("\"seen\""),
        "the shutdown called the caller's mount: {asked}"
    );
    let probe = Arc::clone(&s);
    let answers = at_once("a call during a close's shutdown", move || {
        (
            probe.ended_reason(),
            probe.shutdown_outcome(),
            probe.start("x", turn()).unwrap_err(),
            probe.step().unwrap_err(),
            probe.answer(Answer::HostCall(None)).unwrap_err(),
            probe.snapshot().unwrap_err(),
            probe.wait_limit(),
        )
    });
    assert_eq!(answers.0, Some(SessionEnd::Closed), "the reason to come");
    assert_eq!(answers.1, None);
    ended(answers.2, "closed");
    ended(answers.3, "closed");
    ended(answers.4, "closed");
    ended(answers.5, "closed");
    assert_eq!(answers.6, None);
    let asker = Arc::clone(&s);
    at_once("a requested close during a shutdown", move || {
        asker.request_close()
    });
    held.release.send(()).unwrap();
    closing.join().unwrap();
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Finished));
}

#[test]
fn a_close_from_another_thread_ends_a_parked_turn_at_once() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = Arc::new(wv.open_session("life", asking()).unwrap());
    s.start("dhello", turn()).unwrap();
    assert!(matches!(s.step().unwrap(), Next::Event(_)));
    let closer = Arc::clone(&s);
    at_once("a close of a parked turn", move || closer.close());
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
    ended(s.step().unwrap_err(), "closed");
}

#[test]
fn a_close_from_on_output_inside_run_returns_at_once() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = Arc::new(wv.open_session("life", SessionOptions::default()).unwrap());
    let me: Arc<OnceLock<Arc<Session>>> = Arc::new(OnceLock::new());
    me.set(Arc::clone(&s)).ok().unwrap();
    let mine = Arc::clone(&me);
    let mut streamed = TurnOptions::default();
    streamed.on_output = Some(OnOutput::new(move |_| mine.get().unwrap().close()));
    let runner = Arc::clone(&s);
    let ran = at_once("a close from on_output", move || runner.run("x", streamed));
    ended(ran.unwrap_err(), "closed");
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
}

#[test]
fn a_close_from_the_callers_code_during_the_sessions_own_close_returns() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let me: Arc<OnceLock<Arc<Session>>> = Arc::new(OnceLock::new());
    let mine = Arc::clone(&me);
    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let counted = Arc::clone(&calls);
    let mut opts = SessionOptions::default();
    opts.mounts = served(move |_| {
        counted.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        mine.get().unwrap().close();
        Err(wasiverse::FsError::errno(wasiverse::Errno::Acces))
    });
    let s = Arc::new(wv.open_session("life", opts).unwrap());
    me.set(Arc::clone(&s)).ok().unwrap();
    let closer = Arc::clone(&s);
    at_once("a close from the session's own shutdown", move || {
        closer.close()
    });
    assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Finished));
}

#[test]
fn a_close_during_runs_serve_of_a_tool_with_no_limit_returns() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let (told, entered) = mpsc::channel::<()>();
    let (release, wait) = mpsc::channel::<()>();
    let (told, wait) = (Mutex::new(told), Mutex::new(wait));
    let schema = wasiverse::tools::Value::parse(r#"{"type": "object", "properties": {}}"#);
    let stuck = wasiverse::tools::Tool::new("stuck", "Wait.", schema.unwrap(), move |_| {
        let _ = told.lock().unwrap().send(());
        let _ = wait.lock().unwrap().recv();
        Ok(wasiverse::tools::Value::Null)
    })
    .unwrap();
    let mut opts = SessionOptions::default();
    opts.tools = vec![stuck];
    let s = Arc::new(wv.open_session("life", opts).unwrap());
    let runner = Arc::clone(&s);
    let running = std::thread::spawn(move || {
        runner.run(
            r#"d{"v":1,"id":1,"op":"call","tool":"stuck","args":{}}"#,
            TurnOptions::default(),
        )
    });
    entered
        .recv_timeout(BACKSTOP)
        .expect("the tool was called before the backstop");
    let closer = Arc::clone(&s);
    at_once("a close during a tool with no limit", move || {
        closer.close()
    });
    assert_eq!(s.ended_reason(), Some(SessionEnd::Closed));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
    let _ = running.join().unwrap();
    drop(release);
}

#[test]
fn a_session_is_shared_between_threads() {
    fn shared<T: Send + Sync>() {}
    shared::<Session>();
}

#[test]
fn a_step_before_the_last_event_is_answered_is_refused_and_the_turn_stays_parked() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("life", asking()).unwrap();
    s.start("dhello", turn()).unwrap();
    assert!(matches!(
        s.step().unwrap(),
        Next::Event(Event::HostCall { .. })
    ));
    wrong_moment(
        s.step().unwrap_err(),
        "answer the last event before the next step",
    );
    assert_eq!(s.ended_reason(), None, "the session is still open");
    busy(s.start("x", turn()).unwrap_err(), TURN_RUNNING);
    s.answer(Answer::HostCall(Some(b"hi".to_vec()))).unwrap();
    assert!(matches!(s.step().unwrap(), Next::Done(_)));
    assert_eq!(s.run("x", turn()).unwrap().stdout, b"x");
}

/// A tool call the `life` program keeps for its shutdown: a `k` turn of this code.
const KEEP_PING: &str = r#"k{"v":1,"id":7,"op":"call","tool":"ping","args":{}}"#;

/// A count of calls, shared with the caller's function that makes them.
fn counter() -> (
    Arc<std::sync::atomic::AtomicUsize>,
    impl Fn() + Send + Sync + 'static,
) {
    let count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let counted = Arc::clone(&count);
    let bump = move || {
        counted.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    };
    (count, bump)
}

fn calls(count: &std::sync::atomic::AtomicUsize) -> usize {
    count.load(std::sync::atomic::Ordering::SeqCst)
}

/// A writable folder the program sees as its only one, descriptor 3: the shutdown writes `seen`
/// there.
fn seen_folder(dir: &Path) -> Vec<wasiverse::Grant> {
    vec![wasiverse::Grant::writable(dir.to_path_buf(), "/w")]
}

fn seen(dir: &Path) -> String {
    String::from_utf8(std::fs::read(dir.join("seen")).expect("the shutdown wrote `seen`")).unwrap()
}

/// How a session the test opened is let go of.
#[derive(Clone, Copy, Debug)]
enum Ending {
    Close,
    RequestClose,
    Drop,
}

impl Ending {
    const ALL: [Ending; 3] = [Ending::Close, Ending::RequestClose, Ending::Drop];

    fn end(self, s: Session) {
        match self {
            Ending::Close => s.close(),
            Ending::RequestClose => s.request_close(),
            Ending::Drop => drop(s),
        }
    }
}

#[test]
fn a_close_calls_no_host_function_and_the_programs_call_fails() {
    for ending in Ending::ALL {
        let store = TempDir::new().unwrap();
        let folder = TempDir::new().unwrap();
        let wv = front_door(store.path());
        let (count, bump) = counter();
        let mut opts = SessionOptions::default();
        opts.on_host_call = Some(OnHostCall::new(move |_| {
            bump();
            Some(b"answered".to_vec())
        }));
        opts.grants = seen_folder(folder.path());
        let s = wv.open_session("life", opts).unwrap();
        s.run("x", turn()).unwrap();
        ending.end(s);
        assert_eq!(calls(&count), 0, "{ending:?}: the shutdown called the host");
        assert_eq!(seen(folder.path()), "fault", "{ending:?}");
    }
}

#[test]
fn a_close_calls_no_tool_and_no_gate_and_the_program_is_told_its_call_was_denied() {
    for ending in Ending::ALL {
        let store = TempDir::new().unwrap();
        let folder = TempDir::new().unwrap();
        let wv = front_door(store.path());
        let (tool_calls, bump_tool) = counter();
        let (gate_calls, bump_gate) = counter();
        let schema = wasiverse::tools::Value::parse(r#"{"type": "object", "properties": {}}"#);
        let ping = wasiverse::tools::Tool::new("ping", "Count.", schema.unwrap(), move |_| {
            bump_tool();
            Ok(wasiverse::tools::Value::Null)
        })
        .unwrap();
        let mut opts = SessionOptions::default();
        opts.tools = vec![ping];
        opts.gate = Some(wasiverse::tools::Gate::new(move |_| {
            bump_gate();
            Ok(true)
        }));
        opts.grants = seen_folder(folder.path());
        let s = wv.open_session("life", opts).unwrap();
        s.run(KEEP_PING, turn()).unwrap();
        ending.end(s);
        assert_eq!(
            calls(&tool_calls),
            0,
            "{ending:?}: the shutdown ran the tool"
        );
        assert_eq!(
            calls(&gate_calls),
            0,
            "{ending:?}: the shutdown asked the gate"
        );
        assert_eq!(
            seen(folder.path()),
            r#"{"v":1,"id":7,"ok":false,"error":{"kind":"denied","message":"ping was not called: a session that is closing calls no tool"}}"#,
            "{ending:?}"
        );
    }
}

#[test]
fn a_quits_shutdown_calls_no_tool_and_says_so_as_a_close_does() {
    let store = TempDir::new().unwrap();
    let folder = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let (tool_calls, bump_tool) = counter();
    let schema = wasiverse::tools::Value::parse(r#"{"type": "object", "properties": {}}"#);
    let ping = wasiverse::tools::Tool::new("ping", "Count.", schema.unwrap(), move |_| {
        bump_tool();
        Ok(wasiverse::tools::Value::Null)
    })
    .unwrap();
    let mut opts = SessionOptions::default();
    opts.tools = vec![ping];
    opts.grants = seen_folder(folder.path());
    let s = wv.open_session("life", opts).unwrap();
    s.run(KEEP_PING, turn()).unwrap();
    s.run("q", turn()).unwrap();
    assert_eq!(s.ended_reason(), Some(SessionEnd::Quit));
    assert_eq!(calls(&tool_calls), 0);
    assert_eq!(
        seen(folder.path()),
        r#"{"v":1,"id":7,"ok":false,"error":{"kind":"denied","message":"ping was not called: a session that is closing calls no tool"}}"#,
    );
}

/// A mount whose every file call is counted and refused.
fn refusing_mount(count: &Arc<std::sync::atomic::AtomicUsize>) -> Vec<wasiverse::Mount> {
    let count = Arc::clone(count);
    served(move |_| {
        count.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        Err(wasiverse::FsError::errno(wasiverse::Errno::Acces))
    })
}

#[test]
fn a_shutdowns_file_calls_reach_the_callers_mount_at_a_close_and_at_a_quit() {
    for quit in [false, true] {
        let store = TempDir::new().unwrap();
        let wv = front_door(store.path());
        let count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let mut opts = SessionOptions::default();
        opts.mounts = refusing_mount(&count);
        let s = wv.open_session("life", opts).unwrap();
        s.run("x", turn()).unwrap();
        let before = calls(&count);
        if quit {
            s.run("q", turn()).unwrap();
        } else {
            s.close();
        }
        assert!(
            calls(&count) > before,
            "quit {quit}: the mount was not asked"
        );
    }
}

#[test]
fn an_idle_or_lifetime_end_runs_no_shutdown_and_calls_nothing_of_the_callers() {
    for idle in [true, false] {
        let store = TempDir::new().unwrap();
        let folder = TempDir::new().unwrap();
        let wv = front_door(store.path());
        let (count, bump) = counter();
        let bound = Some(Duration::from_millis(1));
        let mut opts = SessionOptions::default();
        opts.on_host_call = Some(OnHostCall::new(move |_| {
            bump();
            None
        }));
        opts.grants = seen_folder(folder.path());
        opts.idle_timeout = if idle { bound } else { None };
        opts.lifetime = if idle { None } else { bound };
        let s = wv.open_session("life", opts).unwrap();
        let reason = wasiverse::internal::wait_ended(&s, BACKSTOP);
        let want = if idle { "idle" } else { "lifetime" };
        assert_eq!(reason.as_deref(), Some(want));
        assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
        assert_eq!(calls(&count), 0);
        assert!(!folder.path().join("seen").exists());
    }
}
