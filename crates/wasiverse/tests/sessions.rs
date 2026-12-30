#![forbid(unsafe_code)]
//! Sessions, checkpoints and forks at the front door, on a store made for each check. The
//! programs are the session program the checks of every library share
//! (`crates/wasiverse-node/test/fixtures/session_program.wat`) under three catalog entries:
//! `toy` and `twin` have sessions and snapshots, `quiet` has sessions alone, and `plain` has
//! neither. The package listing is checked on the built-in catalog.

mod common;

use std::collections::BTreeMap;
use std::path::Path;
use std::time::Duration;
use tempfile::TempDir;
use wasiverse::{Cache, WasiverseOptions};
use wasiverse::{Error, RunOptions, SessionOptions, Snapshot, TurnOptions, Wasiverse};
use wasiverse::{SessionEnd, ShutdownOutcome, StopReason};
use wasiverse_catalog::sha256_hex;

use common::{empty_wasm, fixture};

fn reactor() -> Vec<u8> {
    common::node_fixture("session_program.wat")
}

/// The conformance suite's session program, whose `d` turns send their code as a host frame.
fn door_reactor() -> Vec<u8> {
    fixture("session_reactor.wat")
}

fn entry(
    name: &str,
    aliases: &str,
    sessions: bool,
    snapshots: bool,
    file: (&str, &[u8]),
) -> String {
    let flags = format!(
        "aliases = [{aliases}]\nsessions = {sessions}\nsnapshots = {snapshots}\ntools = false"
    );
    common::program_toml(name, &flags, file.0, file.1)
}

/// A front door over `store`, whose catalog holds the four programs and whose folder holds
/// the files their runs read.
fn front_door(store: &Path) -> Wasiverse {
    let reactor = reactor();
    let command = empty_wasm();
    let plain = entry("plain", "", false, false, ("plain", &command));
    // Notices a download keeps and a run never reads; the store does not hold them here.
    let notices = format!(
        "\n[[programs.files]]\nrole = \"notices\"\nasset_name = \"plain-notices.zip\"\n\
         local_path = \"plain/plain-notices.zip\"\nsize_bytes = 3\nsha256 = \"{}\"\n",
        sha256_hex(b"abc")
    );
    for (name, bytes) in [
        ("toy", &reactor),
        ("twin", &reactor),
        ("quiet", &reactor),
        ("plain", &command),
    ] {
        common::install(store, name, bytes);
    }
    common::catalog_door(
        store,
        &[
            entry("toy", "\"toy-alias\"", true, true, ("reactor", &reactor)),
            entry("twin", "", true, true, ("reactor", &reactor)),
            entry("quiet", "", true, false, ("reactor", &reactor)),
            plain + &notices,
        ],
    )
}

/// A front door over `store` whose one program, `doorman`, has sessions and the host door.
fn door_front_door(store: &Path) -> Wasiverse {
    let doorman = door_reactor();
    common::install(store, "doorman", &doorman);
    let program = entry("doorman", "", true, false, ("reactor", &doorman));
    common::catalog_door(store, &[program.replace("tools = false", "tools = true")])
}

fn fork_of(image: &Snapshot) -> SessionOptions {
    {
        let mut o = SessionOptions::default();
        o.snapshot = Some(image.clone());
        o
    }
}

#[test]
fn a_session_opens_by_name_and_keeps_its_state_across_turns() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("toy", SessionOptions::default()).unwrap();
    assert_eq!(s.program(), "toy");
    assert_eq!(
        s.run("one;", TurnOptions::default()).unwrap().stdout,
        b"one;"
    );
    let mut with_stdin = TurnOptions::default();
    with_stdin.stdin = b"<in>".to_vec();
    assert_eq!(s.run("two;", with_stdin).unwrap().stdout, b"<in>one;two;");
    let exited = s.run("x", TurnOptions::default()).unwrap();
    assert_eq!((exited.exit_code, s.ended_reason()), (Some(3), None));
    assert_eq!(s.shutdown_outcome(), None);
    let quit = s.run("q", TurnOptions::default()).unwrap();
    assert_eq!(
        (quit.exit_code, s.ended_reason()),
        (Some(7), Some(SessionEnd::Quit))
    );
    assert!(s.shutdown_outcome().is_some());
    let Err(Error::SessionEnded { reason, .. }) = s.run("three;", TurnOptions::default()) else {
        panic!("a turn after the session quit must be refused");
    };
    assert_eq!(reason, "quit");
}

#[test]
fn a_session_gets_its_name_as_given_and_the_callers_environment() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let mut opts = SessionOptions::default();
    opts.env = BTreeMap::from([("K".to_string(), "v".to_string())]);
    let s = wv.open_session("toy-alias", opts).unwrap();
    assert_eq!(
        s.run("a", TurnOptions::default()).unwrap().stdout,
        b"toy-alias\0"
    );
    assert_eq!(s.run("e", TurnOptions::default()).unwrap().stdout, b"K=v\0");
}

#[test]
fn a_session_ends_on_idle_by_default_and_has_no_lifetime_unless_given() {
    let opts = SessionOptions::default();
    assert_eq!(
        (opts.idle_timeout, opts.lifetime, opts.shutdown_timeout),
        (Some(Duration::from_secs(900)), None, Duration::from_secs(5))
    );
}

#[test]
fn a_program_without_sessions_or_snapshots_is_refused_by_name() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let no_sessions = wv
        .open_session("plain", SessionOptions::default())
        .err()
        .unwrap();
    assert_eq!(
        no_sessions.to_string(),
        "'plain' has no sessions; programs with sessions: quiet, toy, twin"
    );
    assert!(matches!(
        wv.open_session("nope", SessionOptions::default()),
        Err(Error::UnknownProgram { .. })
    ));
    let quiet = wv.open_session("quiet", SessionOptions::default()).unwrap();
    quiet.run("one;", TurnOptions::default()).unwrap();
    assert_eq!(
        quiet.snapshot().err().unwrap().to_string(),
        "'quiet' has no snapshots, so its session cannot be snapshotted; \
         programs with snapshots: toy, twin"
    );
    assert_eq!(
        quiet.run("two;", TurnOptions::default()).unwrap().stdout,
        b"one;two;"
    );
    let toy = wv.open_session("toy", SessionOptions::default()).unwrap();
    toy.run("one;", TurnOptions::default()).unwrap();
    let image = toy.snapshot().unwrap();
    assert_eq!(
        wv.open_session("quiet", fork_of(&image))
            .err()
            .unwrap()
            .to_string(),
        "'quiet' has no snapshots, so a session of it cannot start from one; \
         programs with snapshots: toy, twin"
    );
    let mut from_image = RunOptions::default();
    from_image.snapshot = Some(image);
    assert_eq!(
        wv.run("quiet", &[], from_image).err().unwrap().to_string(),
        "'quiet' has no snapshots, so a run of it cannot start from one; \
         programs with snapshots: toy, twin"
    );
}

#[test]
fn a_checkpoint_forks_sessions_and_runs_that_start_where_it_was_taken() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let base = wv.open_session("toy", SessionOptions::default()).unwrap();
    base.run("one;", TurnOptions::default()).unwrap();
    let image = base.snapshot().unwrap();
    base.run("base;", TurnOptions::default()).unwrap();
    let origin = image.origin();
    assert_eq!(
        (origin.program.as_str(), origin.made_from.as_str()),
        ("toy", "session")
    );
    assert_eq!(origin.wasm_sha256, sha256_hex(&reactor()));
    assert_eq!(origin.made_at.len(), "2026-12-17T00:00:00Z".len());
    let a = wv.open_session("toy", fork_of(&image)).unwrap();
    let b = wv.open_session("toy-alias", fork_of(&image)).unwrap();
    assert_eq!(
        a.run("two;", TurnOptions::default()).unwrap().stdout,
        b"one;two;"
    );
    assert_eq!(
        b.run("three;", TurnOptions::default()).unwrap().stdout,
        b"one;three;"
    );
    let saved = TempDir::new().unwrap();
    let path = saved.path().join("toy.wpsnap");
    image.save(&path).unwrap();
    let loaded = Snapshot::load(&path).unwrap();
    assert_eq!(loaded.origin(), image.origin());
    wv.check_snapshot(&loaded).unwrap();
    let c = wv.open_session("toy", fork_of(&loaded)).unwrap();
    assert_eq!(
        c.run("four;", TurnOptions::default()).unwrap().stdout,
        b"one;four;"
    );
    let mut from_image = RunOptions::default();
    from_image.snapshot = Some(loaded);
    let out = wv.run("toy", &[], from_image).unwrap();
    assert_eq!((out.exit_code, out.stdout), (Some(0), b"one;".to_vec()));
}

/// A clone of a snapshot is a second name for one memory, so handing one to a start copies none
/// of its bytes.
#[test]
fn a_clone_of_a_snapshot_shares_its_memory() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let image = wv
        .make_snapshot("toy", "one;", SessionOptions::default())
        .unwrap();
    assert_eq!(image.clone().memory().as_ptr(), image.memory().as_ptr());
}

#[test]
fn one_programs_image_is_refused_by_name_for_another() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let toy = wv.open_session("toy", SessionOptions::default()).unwrap();
    toy.run("one;", TurnOptions::default()).unwrap();
    let image = toy.snapshot().unwrap();
    let refused =
        "snapshot mismatch: this snapshot was made by 'toy', so 'twin' cannot start from it";
    let by_session = wv.open_session("twin", fork_of(&image)).err().unwrap();
    assert_eq!(by_session.to_string(), refused);
    let mut from_image = RunOptions::default();
    from_image.snapshot = Some(image);
    assert_eq!(
        wv.run("twin", &[], from_image).err().unwrap().to_string(),
        refused
    );
}

#[test]
fn an_image_is_refused_once_its_programs_file_changes() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let toy = wv.open_session("toy", SessionOptions::default()).unwrap();
    toy.run("one;", TurnOptions::default()).unwrap();
    let image = toy.snapshot().unwrap();
    wv.check_snapshot(&image).unwrap();
    std::fs::write(
        store.path().join("v0.1.0/toy/toy.wasm"),
        wat::parse_str(r#"(module (memory (export "memory") 1))"#).unwrap(),
    )
    .unwrap();
    let Err(Error::Prepare { program, step, .. }) = wv.check_snapshot(&image) else {
        panic!("a changed file must be refused");
    };
    assert_eq!(
        (program.as_str(), step),
        ("toy", wasiverse::PrepareStep::Verify)
    );
    assert!(wv.open_session("toy", fork_of(&image)).is_err());
}

/// A file is remembered once it has been left alone for 2 seconds.
fn let_the_store_settle() {
    std::thread::sleep(Duration::from_millis(2100));
}

/// A run and a session that found their file right do not keep a later one from finding it
/// changed.
#[test]
fn a_run_after_its_program_file_changed_is_refused() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let start = |name| match name {
        "plain" => wv.run(name, &[], RunOptions::default()).map(drop),
        _ => wv.open_session(name, SessionOptions::default()).map(drop),
    };
    let_the_store_settle();
    for name in ["plain", "toy"] {
        start(name).unwrap();
        start(name).unwrap();
        let path = store.path().join(format!("v0.1.0/{name}/{name}.wasm"));
        let mut bytes = std::fs::read(&path).unwrap();
        *bytes.last_mut().unwrap() ^= 1;
        std::fs::write(&path, bytes).unwrap();
        let Err(Error::Prepare { program, step, .. }) = start(name) else {
            panic!("a changed file must be refused");
        };
        assert_eq!(
            (program.as_str(), step),
            (name, wasiverse::PrepareStep::Verify)
        );
    }
}

/// A start finds the file as an earlier one left it. A check asks whether it is right now, and a
/// new snapshot writes its digest down, so each reads it whole.
#[test]
#[cfg(unix)]
fn a_later_start_reads_no_file_whole_and_a_check_or_a_new_snapshot_does() {
    let store = TempDir::new().unwrap();
    let reactor = reactor();
    common::install(store.path(), "toy", &reactor);
    common::install(store.path(), "python", &reactor);
    let wv = common::catalog_door(
        store.path(),
        &[
            entry("toy", "", true, true, ("reactor", &reactor)),
            entry("python", "", true, true, ("snapshot", &reactor)),
        ],
    );
    let reads = |call: &dyn Fn()| {
        let before = wasiverse_store::whole_reads();
        call();
        wasiverse_store::whole_reads() - before
    };
    // A start may always read again, as it does when another holds the table of what is
    // remembered, so it has a few goes at reading nothing.
    let comes_to_read_none = |start: &dyn Fn()| (0..5).any(|_| reads(start) == 0);
    let_the_store_settle();
    let open = || drop(wv.open_session("toy", SessionOptions::default()).unwrap());
    assert_eq!(reads(&open), 1);
    assert!(comes_to_read_none(&open));
    // The one file stands in for Python's too, and has no step to make a snapshot with. The file
    // is read before that is known.
    for name in ["toy", "python"] {
        let make = || drop(wv.make_snapshot(name, "one;", SessionOptions::default()));
        for _ in 0..5 {
            assert_eq!(reads(&make), 1, "{name}");
        }
    }
    let image = wv
        .make_snapshot("toy", "one;", SessionOptions::default())
        .unwrap();
    let check = || wv.check_snapshot(&image).unwrap();
    for _ in 0..5 {
        assert_eq!(reads(&check), 1);
    }
    let run = || {
        let mut from_image = RunOptions::default();
        from_image.snapshot = Some(image.clone());
        wv.run("toy", &[], from_image).unwrap();
    };
    assert!(comes_to_read_none(&run));
}

#[test]
fn the_package_listing_is_pythons_and_refuses_another_name() {
    let store = TempDir::new().unwrap();
    let wv = Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.path().to_path_buf());
        o
    })
    .unwrap();
    assert_eq!(
        wv.packages("jq").err().unwrap().to_string(),
        "'jq' has no package listing; only 'python' has one today"
    );
    assert_eq!(
        wv.packages("jaq").err().unwrap().to_string(),
        "'jaq' has no package listing; only 'python' has one today"
    );
    let unknown = wv.packages("nope").err().unwrap().to_string();
    assert!(
        unknown.starts_with("unknown name 'nope'; known names: "),
        "{unknown}"
    );
    assert!(matches!(
        wv.packages("python3"),
        Err(Error::NotDownloaded { ref program, .. }) if program == "python"
    ));
}

#[test]
fn a_turn_steps_by_hand_streams_its_output_and_records_where_the_session_started() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("toy", SessionOptions::default()).unwrap();
    let mut streamed = TurnOptions::default();
    streamed.on_output = Some(wasiverse::OnOutput::new(|_| {}));
    s.start("one;", streamed).unwrap();
    assert!(s.start("two;", TurnOptions::default()).is_err());
    let mut chunks = Vec::new();
    let done = loop {
        match s.step().unwrap() {
            wasiverse::Next::Done(done) => break done,
            wasiverse::Next::Event(wasiverse::Event::Output(chunk)) => chunks.extend(chunk.data),
            wasiverse::Next::Event(other) => panic!("unexpected event {other:?}"),
        }
    };
    assert_eq!(done.stdout, b"one;");
    assert_eq!(chunks, b"one;");
    assert_eq!(done.snapshot_memory_sha256, None);
    assert!(s.step().is_err());
    let image = s.snapshot().unwrap();
    let fork = wv.open_session("toy", fork_of(&image)).unwrap();
    let again = fork.run("two;", TurnOptions::default()).unwrap();
    assert_eq!(again.stdout, b"one;two;");
    assert_eq!(
        again.snapshot_memory_sha256.as_deref(),
        Some(image.origin().memory_sha256.as_str())
    );
}

#[test]
fn make_snapshot_runs_code_in_a_new_session_and_keeps_its_memory() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let image = wv
        .make_snapshot("toy", "one;", SessionOptions::default())
        .unwrap();
    let s = wv.open_session("toy", fork_of(&image)).unwrap();
    assert_eq!(
        s.run("two;", TurnOptions::default()).unwrap().stdout,
        b"one;two;"
    );
    let refused = wv
        .make_snapshot("quiet", "one;", SessionOptions::default())
        .unwrap_err();
    assert!(refused.to_string().starts_with("'quiet' has no snapshots"));
}

#[test]
fn a_snapshots_deadline_is_the_one_its_caller_named_or_ten_minutes() {
    // A caller who names the session's own minute for a snapshot gets a minute, not the ten a
    // caller who names nothing gets; one who lifts the deadline gets none. A turn's limit is a
    // field of its own.
    let minute = Duration::from_secs(60);
    let named = |timeout| {
        let mut o = SessionOptions::default();
        o.snapshot_timeout = timeout;
        o
    };
    let unnamed = SessionOptions::default();
    assert_eq!(unnamed.snapshot_timeout, Some(Duration::from_secs(600)));
    assert_eq!(unnamed.timeout, Some(minute));
    assert_eq!(named(Some(minute)).snapshot_timeout, Some(minute));
    assert_eq!(named(Some(minute)).timeout, Some(minute));
    assert_eq!(named(None).snapshot_timeout, None);
    assert_eq!(named(None).timeout, Some(minute));
    let short = Duration::from_secs(5);
    assert_eq!(named(Some(short)).snapshot_timeout, Some(short));
}

#[test]
fn a_streamed_turn_keeps_the_sessions_output_limit() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let mut opts = SessionOptions::default();
    opts.max_output_bytes = Some(4);
    let s = wv.open_session("toy", opts).unwrap();
    let plain = s.run("bcdefg;", TurnOptions::default()).unwrap();
    assert_eq!(plain.stdout, b"bcde");
    assert_eq!(plain.truncated, vec![wasiverse::OutputStream::Stdout]);
    let seen: std::sync::Arc<std::sync::Mutex<Vec<u8>>> = Default::default();
    let sink = std::sync::Arc::clone(&seen);
    let mut streamed = TurnOptions::default();
    streamed.on_output = Some(wasiverse::OnOutput::new(move |c| {
        sink.lock().unwrap().extend_from_slice(&c.data)
    }));
    let done = s.run("hi;", streamed).unwrap();
    assert_eq!(done.stdout, b"bcde");
    assert_eq!(done.truncated, vec![wasiverse::OutputStream::Stdout]);
    assert_eq!(*seen.lock().unwrap(), b"bcde");
    let mut lifted = TurnOptions::default();
    lifted.max_output_bytes = Some(None);
    assert_eq!(s.run("j;", lifted).unwrap().stdout, b"bcdefg;hi;j;");
}

#[test]
fn a_turn_stepped_by_hand_keeps_its_own_limits() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("toy", SessionOptions::default()).unwrap();
    let mut limited = TurnOptions::default();
    limited.max_output_bytes = Some(Some(3));
    s.start("bcdefg;", limited).unwrap();
    let wasiverse::Next::Done(done) = s.step().unwrap() else {
        panic!("the turn asks for nothing, so its first step ends it");
    };
    assert_eq!(done.stdout, b"bcd");
    assert_eq!(done.truncated, vec![wasiverse::OutputStream::Stdout]);
    let whole = s.run("g;", TurnOptions::default()).unwrap();
    assert_eq!(whole.stdout, b"bcdefg;g;");
}

#[test]
fn a_turn_cancelled_before_it_starts_runs_nothing_and_ends_the_session() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("toy", SessionOptions::default()).unwrap();
    s.run("one;", TurnOptions::default()).unwrap();
    let cancel = wasiverse::CancelHandle::new();
    cancel.cancel();
    let mut stopped = TurnOptions::default();
    stopped.cancel = Some(cancel);
    let done = s.run("two;", stopped).unwrap();
    assert_eq!(done.stopped, Some(StopReason::Cancelled));
    assert_eq!(done.stdout, b"");
    assert_eq!(
        s.ended_reason(),
        Some(wasiverse::SessionEnd::Stopped(StopReason::Cancelled))
    );
    let next = s.run("three;", TurnOptions::default());
    assert!(
        matches!(&next, Err(wasiverse::Error::SessionEnded { reason, .. }) if reason == "cancelled"),
        "{next:?}"
    );
}

#[test]
fn each_turn_of_a_session_with_tools_has_its_own_frames_and_record() {
    let store = TempDir::new().unwrap();
    let wv = door_front_door(store.path());
    let schema = wasiverse::tools::Value::parse(r#"{"type": "object", "properties": {}}"#);
    let nothing = wasiverse::tools::Tool::new("nothing", "Nothing.", schema.unwrap(), |_| {
        Ok(wasiverse::tools::Value::Null)
    })
    .unwrap();
    let mut opts = SessionOptions::default();
    opts.tools = vec![nothing];
    opts.max_tool_requests = Some(1);
    let s = wv.open_session("doorman", opts).unwrap();
    let not_json = concat!(
        r#"{"v":1,"id":null,"ok":false,"error":{"kind":"protocol","#,
        r#""message":"the frame is not JSON (Expecting value: line 1 column 1 (char 0))"}}"#
    );
    for _ in 0..2 {
        let done = s.run("d-not-json", TurnOptions::default()).unwrap();
        assert_eq!(String::from_utf8(done.stdout).unwrap(), not_json);
        let record = done.tools.expect("a turn with tools keeps a record");
        assert_eq!((record.requests, record.outcomes[0].seq), (1, 1));
    }
    let without = s.run("i", TurnOptions::default()).unwrap();
    assert_eq!(without.tools.map(|r| r.requests), Some(0));
}

#[test]
fn a_session_refuses_tools_with_a_host_and_a_gate_without_tools() {
    let store = TempDir::new().unwrap();
    let wv = door_front_door(store.path());
    let mut opts = SessionOptions::default();
    opts.gate = Some(wasiverse::tools::Gate::new(|_| Ok(true)));
    let Err(Error::Invalid { message }) = wv.open_session("doorman", opts) else {
        panic!("a gate without tools must be refused");
    };
    assert_eq!(message, "gate requires tools");
}

#[test]
fn a_program_is_installed_and_runs_with_only_the_files_a_run_reads() {
    let store = tempfile::TempDir::new().unwrap();
    let wv = front_door(store.path());
    let plain = wv
        .catalog()
        .into_iter()
        .find(|p| p.name == "plain")
        .unwrap();
    assert!(plain.downloaded);
    let done = wv.run("plain", &[], RunOptions::default()).unwrap();
    assert_eq!(done.exit_code, Some(0));
    std::fs::remove_file(store.path().join("v0.1.0/plain/plain.wasm")).unwrap();
    let gone = wv
        .catalog()
        .into_iter()
        .find(|p| p.name == "plain")
        .unwrap();
    assert!(!gone.downloaded);
    assert!(matches!(
        wv.run("plain", &[], RunOptions::default()),
        Err(Error::NotDownloaded { .. })
    ));
}

#[test]
fn a_snapshot_of_packages_is_pythons_alone() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    for from in [
        wasiverse::SnapshotFrom::AllPackages,
        wasiverse::SnapshotFrom::Packages(vec!["numpy".into()]),
    ] {
        let refused = wv.make_snapshot("toy", from, SessionOptions::default());
        assert!(
            matches!(refused, Err(Error::NotSupported { .. })),
            "{refused:?}"
        );
    }
}

#[test]
fn a_closed_session_says_its_program_shut_down() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("toy", SessionOptions::default()).unwrap();
    s.run("one;", TurnOptions::default()).unwrap();
    s.close();
    assert_eq!(
        (s.ended_reason(), s.shutdown_outcome()),
        (Some(SessionEnd::Closed), Some(ShutdownOutcome::Finished))
    );
}

#[test]
fn a_private_root_lasts_as_long_as_its_session() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let mut opts = SessionOptions::default();
    opts.root = Some(wasiverse::Root::Private);
    let s = wv.open_session("toy", opts).unwrap();
    let root = s.private_root().unwrap().to_path_buf();
    assert!(root.is_dir());
    s.close();
    assert!(
        root.is_dir(),
        "a closed session keeps its folder until it is dropped"
    );
    drop(s);
    assert!(!root.exists());
    let plain = wv.open_session("toy", SessionOptions::default()).unwrap();
    assert!(plain.private_root().is_none());
}

/// A standard-library zip that lists the one package `name`.
fn stdlib_zip(name: &str, version: &str) -> Vec<u8> {
    use std::io::Write as _;
    let mut zip = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
    let metadata = format!("{name}-{version}.dist-info/METADATA");
    zip.start_file::<_, ()>(metadata, Default::default())
        .unwrap();
    zip.write_all(format!("Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n").as_bytes())
        .unwrap();
    zip.finish().unwrap().into_inner()
}

/// A store holding a `python` entry of a plain module, a standard-library zip with one package,
/// and the set's MANIFEST, each pinned to the bytes given; the files in `kept` are written.
fn listing_store(store: &Path, stdlib_on_disk: &[u8], kept: &[&str]) -> Wasiverse {
    let stdlib = stdlib_zip("demo", "1.0");
    let guest = empty_wasm();
    let files: [(&str, &str, &[u8]); 3] = [
        ("plain", "python.wasm", &guest),
        ("stdlib", "python-stdlib.zip", &stdlib),
        ("manifest", "MANIFEST", b"the set's manifest\n"),
    ];
    let mut toml = String::from(
        "schema_version = 1\nrelease_tag = \"v0.1.0\"\nwasmtime_version = \"51.0\"\n\
         base_url = \"https://example.invalid\"\n\n[[programs]]\nname = \"python\"\n\
         aliases = []\ntier = 1\nversion = \"3.15\"\nlicense = \"PSF\"\n\
         exec_model = \"command\"\ndescription = \"Python\"\n",
    );
    for (role, name, bytes) in files {
        toml.push_str(&format!(
            "\n[[programs.files]]\nrole = \"{role}\"\nasset_name = \"{name}\"\n\
             local_path = \"python/{name}\"\nsize_bytes = {}\nsha256 = \"{}\"\n",
            bytes.len(),
            sha256_hex(bytes)
        ));
        if kept.contains(&name) {
            let on_disk = if role == "stdlib" {
                stdlib_on_disk
            } else {
                bytes
            };
            let on_disk = if on_disk.is_empty() { bytes } else { on_disk };
            let path = store.join("v0.1.0").join("python").join(name);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, on_disk).unwrap();
        }
    }
    Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.to_path_buf());
        o.catalog = Some(wasiverse::Catalog::from_toml_str(&toml).unwrap());
        o.cache = Cache::Off;
        o
    })
    .unwrap()
}

/// Another file may take the standard library's name between the listing's check and its read.
/// The listing reads the file it checked, so it never lists what another file holds.
#[cfg(unix)]
#[test]
fn the_package_listing_reads_the_file_it_checked() {
    let every = ["python.wasm", "python-stdlib.zip", "MANIFEST"];
    let store = TempDir::new().unwrap();
    let wv = listing_store(store.path(), b"", &every);
    let zip = store.path().join("v0.1.0/python/python-stdlib.zip");
    let good = std::fs::read(&zip).unwrap();
    let other = stdlib_zip("other", "9.9");
    let (stop, left) = (std::sync::atomic::AtomicBool::new(false), store.path());
    std::thread::scope(|threads| {
        threads.spawn(|| {
            while !stop.load(std::sync::atomic::Ordering::Relaxed) {
                for bytes in [&other, &good] {
                    std::fs::write(left.join("next"), bytes).unwrap();
                    std::fs::rename(left.join("next"), &zip).unwrap();
                }
            }
        });
        for _ in 0..3000 {
            let said = match wv.packages("python") {
                Ok(listed) => listed[0].to_string(),
                Err(e) => e.to_string(),
            };
            if said != "demo 1.0" && !said.contains("SHA-256 mismatch") {
                stop.store(true, std::sync::atomic::Ordering::Relaxed);
                panic!("{said}");
            }
        }
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
    });
}

/// The listing finds the Python set as a run does: the guest and the standard-library zip it
/// reads. A set without them is not downloaded; a set whose zip changed is in the store and
/// does not match its pins, as a run says; and a file the listing never reads, such as the
/// set's MANIFEST, neither blocks it nor is checked.
#[test]
fn the_package_listing_finds_the_python_set_as_a_run_does() {
    let every = ["python.wasm", "python-stdlib.zip", "MANIFEST"];
    let store = TempDir::new().unwrap();
    let listed = listing_store(store.path(), b"", &every)
        .packages("python")
        .unwrap();
    assert_eq!(listed.len(), 1);
    assert_eq!(listed[0].to_string(), "demo 1.0");

    let store = TempDir::new().unwrap();
    let wv = listing_store(store.path(), b"", &["python.wasm", "python-stdlib.zip"]);
    assert_eq!(
        wv.packages("python").unwrap().len(),
        1,
        "no MANIFEST needed"
    );

    let store = TempDir::new().unwrap();
    let wv = listing_store(store.path(), b"", &[]);
    assert!(matches!(
        wv.packages("python"),
        Err(Error::NotDownloaded { .. })
    ));

    let store = TempDir::new().unwrap();
    let wv = listing_store(store.path(), b"not the zip", &every);
    let err = wv.packages("python").unwrap_err();
    assert!(
        matches!(
            err,
            Error::Prepare {
                step: wasiverse::PrepareStep::Verify,
                ..
            }
        ),
        "{err}"
    );
    assert!(err.to_string().contains("does not match its pins"), "{err}");
}

/// An answer to a session that has ended says so, as a turn would.
#[test]
fn an_answer_to_an_ended_session_says_it_ended() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let s = wv.open_session("toy", SessionOptions::default()).unwrap();
    s.close();
    let err = s.answer(wasiverse::Answer::HostCall(None)).unwrap_err();
    assert!(
        matches!(err, wasiverse::Error::SessionEnded { .. }),
        "{err:?}"
    );
}

/// How long a test waits for the timer before it fails: a bound that fails the test by name,
/// never a duration the result depends on.
const BACKSTOP: Duration = Duration::from_secs(60);

/// A session idle past its bound ends on the process's timer with no call, its shutdown
/// skipped, and every later turn is refused with the reason.
#[test]
fn an_idle_session_ends_at_its_idle_time_with_no_call_and_skips_its_shutdown() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let mut zero = SessionOptions::default();
    zero.idle_timeout = Some(Duration::ZERO);
    let err = wv
        .open_session("toy", zero)
        .err()
        .expect("a zero idle bound is refused");
    assert!(matches!(err, wasiverse::Error::Invalid { .. }), "{err}");
    let mut opts = SessionOptions::default();
    opts.idle_timeout = Some(Duration::from_millis(1));
    let s = wv.open_session("toy", opts).unwrap();
    let ended = wasiverse::internal::wait_ended(&s, BACKSTOP);
    assert_eq!(
        ended.as_deref(),
        Some("idle"),
        "the timer ends the idle session before the backstop"
    );
    assert_eq!(s.ended_reason(), Some(SessionEnd::Idle));
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
    let err = s.run("x", TurnOptions::default()).unwrap_err();
    assert!(matches!(err, wasiverse::Error::SessionEnded { ref reason, .. } if reason == "idle"));
}

/// A provider that counts the calls it is given and serves none.
struct Counted(std::sync::Arc<std::sync::atomic::AtomicUsize>);

impl wasiverse::HandleFileProvider for Counted {
    fn serve(&self, _: wasiverse::FsRequest) -> Result<wasiverse::FsReply, wasiverse::FsError> {
        self.0.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        Err(wasiverse::FsError::errno(wasiverse::Errno::NoSys))
    }
}

/// The timer ends a session without calling any of the caller's code: not its provider, its
/// gate, or its tool, and its program's shutdown is skipped.
#[test]
fn the_timer_ends_a_session_without_calling_the_callers_code() {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicUsize, Ordering};
    let store = TempDir::new().unwrap();
    let wv = door_front_door(store.path());
    let calls = Arc::new(AtomicUsize::new(0));
    let (by_tool, by_gate) = (Arc::clone(&calls), Arc::clone(&calls));
    let schema = wasiverse::tools::Value::parse(r#"{"type": "object", "properties": {}}"#);
    let tool = wasiverse::tools::Tool::new("count", "Count.", schema.unwrap(), move |_| {
        by_tool.fetch_add(1, Ordering::SeqCst);
        Ok(wasiverse::tools::Value::Null)
    })
    .unwrap();
    let mut opts = SessionOptions::default();
    opts.idle_timeout = Some(Duration::from_millis(1));
    opts.tools = vec![tool];
    opts.gate = Some(wasiverse::tools::Gate::new(move |_| {
        by_gate.fetch_add(1, Ordering::SeqCst);
        Ok(true)
    }));
    opts.mounts = vec![wasiverse::Mount::writable(
        wasiverse::MountSource::Provider(Arc::new(Counted(Arc::clone(&calls)))),
        "/work",
    )];
    let s = wv.open_session("doorman", opts).unwrap();
    let at_open = calls.load(Ordering::SeqCst);
    let ended = wasiverse::internal::wait_ended(&s, BACKSTOP);
    assert_eq!(ended.as_deref(), Some("idle"));
    assert_eq!(
        calls.load(Ordering::SeqCst),
        at_open,
        "no call after the open"
    );
    assert_eq!(s.shutdown_outcome(), Some(ShutdownOutcome::Skipped));
}
