#![forbid(unsafe_code)]
//! The catalog's own programs, as this tree builds them under `build/guests`, run by name
//! through the front door: a plain run of each, sessions of JavaScript and Perl, a snapshot of
//! each and two sessions started from it, and a session whose working folder is missing.
//!
//! The front door is given a catalog pinned to `build/guests`, since this machine's build of a
//! program may differ from the build the catalog pins. A check whose programs are not built says so on standard error
//! and passes; where `WASIVERSE_REQUIRE_BUILT_GUESTS` is `1`, the programs were just built, and
//! the same absence fails it.

use std::path::PathBuf;
use tempfile::TempDir;
use wasiverse::{
    Cache, Completed, Error, Grant, RunOptions, SessionOptions, TurnOptions, Wasiverse,
    WasiverseOptions,
};
use wasiverse::{SessionEnd, StopReason};
use wasiverse_catalog::{CatalogManifest, sha256_hex};
use wasiverse_store::ArtifactStore;
use wasiverse_store::download::DownloadSource;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
}

fn guests() -> PathBuf {
    repo_root().join("build").join("guests")
}

/// The catalog with each program file found under `build/guests` pinned to the bytes there:
/// the unpacked file by its name in the store, and the release asset by its asset name. A file
/// not found keeps its pin, and so does a precompiled module. Every file is still checked against
/// its pin when it is installed and read.
fn pinned_to_built(mut manifest: CatalogManifest) -> CatalogManifest {
    let digest = |name: &str| -> Option<(String, u64)> {
        let bytes = std::fs::read(guests().join(name)).ok()?;
        Some((sha256_hex(&bytes), bytes.len() as u64))
    };
    for file in manifest.programs.iter_mut().flat_map(|p| &mut p.files) {
        if file.role == "cwasm" {
            continue;
        }
        let name = file
            .local_path
            .rsplit('/')
            .next()
            .unwrap_or_default()
            .to_string();
        if let Some((sha256, size)) = digest(&name) {
            file.sha256 = sha256;
            file.size_bytes = size;
        }
        if file.asset_name != name
            && let Some((sha256, size)) = digest(&file.asset_name)
        {
            file.compressed_sha256 = Some(sha256);
            file.compressed_size_bytes = Some(size);
        }
    }
    manifest
}

/// A front door over a new store holding `names`, installed from `build/guests` and pinned to
/// it, with the tests' compiled-module cache; `None` when a file of theirs is not built.
fn front_door(names: &[&str]) -> Option<(TempDir, Wasiverse)> {
    let manifest = CatalogManifest::embedded().unwrap();
    let mut missing = Vec::new();
    let mut required = false;
    for name in names {
        let entry = manifest.resolve_program(name).unwrap();
        let before = missing.len();
        for file in entry.files.iter().filter(|f| f.role != "cwasm") {
            if !guests().join(&file.asset_name).is_file() {
                missing.push(file.asset_name.clone());
            }
        }
        // Python is built by a recipe of its own, and a job that built none says so by
        // leaving Python's variable unset: the other programs are still required of it.
        let variable = if *name == "python" {
            "WASIVERSE_REQUIRE_TREE_PYTHON_SET"
        } else {
            "WASIVERSE_REQUIRE_BUILT_GUESTS"
        };
        if missing.len() > before && std::env::var(variable).as_deref() == Ok("1") {
            required = true;
        }
    }
    if !missing.is_empty() {
        let reason = format!(
            "not built under build/guests: {}; build the programs first",
            missing.join(", ")
        );
        if required {
            panic!("{reason}");
        }
        eprintln!("skipped: {reason}");
        return None;
    }
    let tmp = TempDir::new().unwrap();
    let catalog = pinned_to_built(manifest);
    let store = ArtifactStore::new(tmp.path().to_path_buf(), catalog.clone());
    for name in names {
        store
            .download_program_from(
                name,
                DownloadSource::Folder(&guests()),
                None,
                "portable",
                &mut |_, _| {},
            )
            .unwrap();
    }
    let wv = Wasiverse::with_options(WasiverseOptions {
        store: Some(tmp.path().to_path_buf()),
        catalog: Some(wasiverse::internal::catalog(catalog)),
        cache: Cache::Folder(repo_root().join("build").join("wasiverse-test-cache")),
        ..WasiverseOptions::default()
    })
    .unwrap();
    Some((tmp, wv))
}

fn text(bytes: &[u8]) -> &str {
    std::str::from_utf8(bytes).unwrap()
}

fn turn(s: &mut wasiverse::Session, code: &str) -> Completed {
    s.run(code, TurnOptions::default()).unwrap()
}

fn out(done: &Completed) -> (Option<u8>, &str, &str) {
    (done.exit_code, text(&done.stdout), text(&done.stderr))
}

fn from(image: &wasiverse::Snapshot) -> SessionOptions {
    SessionOptions {
        snapshot: Some(image.clone()),
        ..SessionOptions::default()
    }
}

/// A plain run: the name, its arguments, standard input, and what it writes to stdout and stderr.
type Case<'a> = (&'a str, &'a [&'a str], &'a [u8], &'a str, &'a str);

#[test]
fn each_program_runs_by_name() {
    let names = ["awk", "sed", "utils", "sqlite3", "rg", "jq", "perl", "js"];
    let Some((_store, wv)) = front_door(&names) else {
        return;
    };
    let work = TempDir::new().unwrap();
    std::fs::write(work.path().join("lines.txt"), "one\ntwo\n").unwrap();
    let with_stdin = |stdin: &[u8]| RunOptions {
        stdin: stdin.to_vec(),
        grants: vec![Grant::read_only(work.path(), "/work")],
        ..RunOptions::default()
    };
    // sqlite3 says on standard error that a sandbox has no home folder, on every surface.
    let no_home = "-- warning: cannot find home directory; cannot read ~/.sqliterc\n";
    let cases: [Case; 8] = [
        ("awk", &["BEGIN { print 1 + 2 }"], b"", "3\n", ""),
        ("sed", &["s/hello/bye/"], b"hello\n", "bye\n", ""),
        ("rev", &[], b"abc\n", "cba\n", ""),
        (
            "sqlite3",
            &[":memory:", "select 1 + 2;"],
            b"",
            "3\n",
            no_home,
        ),
        ("rg", &["two", "/work/lines.txt"], b"", "two\n", ""),
        ("jq", &["-n", "[1,2] | add"], b"", "3\n", ""),
        ("perl", &["-e", "print 6 * 7, qq(\\n)"], b"", "42\n", ""),
        ("js", &["-e", "console.log(6 * 7)"], b"", "42\n", ""),
    ];
    for (name, args, stdin, want, said) in cases {
        let done = wv.run(name, args, with_stdin(stdin)).unwrap();
        assert_eq!(out(&done), (Some(0), want, said), "{name}");
    }
}

#[test]
fn a_javascript_session_keeps_its_declarations_echoes_and_refuses_a_static_import() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    assert_eq!(
        out(&turn(&mut s, "const prices = [3, 4, 5]")),
        (Some(0), "", "")
    );
    assert_eq!(
        out(&turn(&mut s, "prices.reduce((a, b) => a + b, 0)")),
        (Some(0), "12\n", "")
    );
    assert_eq!(
        out(&turn(&mut s, "console.log(prices.length)")),
        (Some(0), "3\n", "")
    );
    assert_eq!(
        out(&turn(&mut s, "prices.push(6); prices.length")),
        (Some(0), "4\n", "")
    );
    assert_eq!(
        out(&turn(
            &mut s,
            "await new Promise((r) => setTimeout(() => r('done'), 10))"
        )),
        (Some(0), "done\n", "")
    );
    assert_eq!(
        out(&turn(&mut s, "import fs from 'node:fs'")),
        (
            Some(1),
            "",
            "SyntaxError: a turn cannot use a static import; \
             write const m = await import(\"node:fs\") instead\n"
        )
    );
    assert_eq!(out(&turn(&mut s, "process.exit(2)")), (Some(2), "", ""));
    assert_eq!(s.ended_reason(), Some(SessionEnd::Quit));
    let Err(Error::SessionEnded { reason }) = s.run("1", TurnOptions::default()) else {
        panic!("a turn after process.exit must be refused");
    };
    assert_eq!(reason, "quit");
}

#[test]
fn a_session_opened_as_bun_takes_typescript() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("bun", SessionOptions::default()).unwrap();
    assert_eq!(
        out(&turn(&mut s, "const n: number = 6; n * 7")),
        (Some(0), "42\n", "")
    );
}

#[test]
fn a_perl_session_keeps_our_and_loses_my() {
    let Some((_store, wv)) = front_door(&["perl"]) else {
        return;
    };
    let mut s = wv.open_session("perl", SessionOptions::default()).unwrap();
    assert_eq!(
        out(&turn(&mut s, "our @prices = (3, 4, 5); my $lost = 1;")),
        (Some(0), "", "")
    );
    assert_eq!(
        out(&turn(
            &mut s,
            "my $sum = 0; $sum += $_ for @prices; print qq($sum\\n)"
        )),
        (Some(0), "12\n", "")
    );
    assert_eq!(
        out(&turn(
            &mut s,
            "print defined $lost ? qq(kept\\n) : qq(gone\\n)"
        )),
        (Some(0), "gone\n", "")
    );
    assert_eq!(
        out(&turn(&mut s, "die qq(nope\\n)")),
        (Some(255), "", "nope\n")
    );
    assert_eq!(out(&turn(&mut s, "exit 4")), (Some(4), "", ""));
    assert_eq!(s.ended_reason(), Some(SessionEnd::Quit));
}

/// Two sessions from one snapshot: each starts with the state at the snapshot, neither sees the
/// other's turns, and their random numbers differ.
fn two_sessions_from_a_snapshot(program: &str, setup: &str, add: &str, read: &str, draw: &str) {
    let Some((_store, wv)) = front_door(&[program]) else {
        return;
    };
    let mut s = wv.open_session(program, SessionOptions::default()).unwrap();
    turn(&mut s, setup);
    let image = s.snapshot().unwrap();
    s.close();
    let mut a = wv.open_session(program, from(&image)).unwrap();
    let mut b = wv.open_session(program, from(&image)).unwrap();
    assert_eq!(out(&turn(&mut a, add)), (Some(0), "42\n", ""), "{program}");
    assert_eq!(out(&turn(&mut b, read)), (Some(0), "40\n", ""), "{program}");
    let (ra, rb) = (turn(&mut a, draw), turn(&mut b, draw));
    assert_eq!(
        (ra.exit_code, rb.exit_code),
        (Some(0), Some(0)),
        "{program}"
    );
    assert_ne!(
        ra.stdout, rb.stdout,
        "{program}: both sessions drew the same numbers"
    );
}

#[test]
fn a_javascript_snapshot_starts_sessions_apart() {
    two_sessions_from_a_snapshot(
        "js",
        "let total = 40",
        "total += 2; total",
        "total",
        "[Math.random(), Math.random()].join(' ')",
    );
}

#[test]
fn a_perl_snapshot_starts_sessions_apart() {
    two_sessions_from_a_snapshot(
        "perl",
        "our $total = 40;",
        "$total += 2; print qq($total\\n)",
        "print qq($total\\n)",
        "print rand(), qq( ), rand(), qq(\\n)",
    );
}

/// A session whose working folder does not exist ends at its first turn: the turn is refused with
/// the program's one line as the reason, whether it is run or stepped, since no code ran.
fn a_missing_working_folder_ends_the_session(program: &str, stepped: bool) {
    let Some((_store, wv)) = front_door(&[program]) else {
        return;
    };
    let work = TempDir::new().unwrap();
    let opts = SessionOptions {
        grants: vec![Grant::read_only(work.path(), "/work")],
        cwd: Some("/work/nowhere".to_string()),
        ..SessionOptions::default()
    };
    let line = "wasiverse: cannot enter working directory /work/nowhere: No such file or directory";
    let s = wv.open_session(program, opts).unwrap();
    let refused = if stepped {
        s.start("1", TurnOptions::default()).unwrap();
        // No code runs, so the first step ends the turn: no event comes before it.
        match s.step() {
            Ok(wasiverse::Next::Event(e)) => panic!("{program}: an event {e:?}"),
            Ok(wasiverse::Next::Done(done)) => panic!("{program}: a result {done:?}"),
            Err(e) => e,
        }
    } else {
        s.run("1", TurnOptions::default()).unwrap_err()
    };
    assert!(
        matches!(&refused, Error::SessionEnded { reason } if reason == line),
        "{program}: {refused:?}"
    );
    let ended = s.ended_reason();
    assert_eq!(
        ended.as_ref().map(SessionEnd::as_str),
        Some(line),
        "{program}"
    );
    assert!(
        matches!(ended, Some(SessionEnd::CwdNotEntered(_))),
        "{program}"
    );
}

#[test]
fn a_session_on_a_missing_folder_ends_at_its_first_turn() {
    a_missing_working_folder_ends_the_session("js", false);
    a_missing_working_folder_ends_the_session("perl", true);
}

fn with_stdin(stdin: &[u8]) -> TurnOptions {
    TurnOptions {
        stdin: stdin.to_vec(),
        ..TurnOptions::default()
    }
}

#[test]
fn a_javascript_timer_that_throws_is_printed_and_the_rest_still_run_in_its_turn() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    let done = turn(
        &mut s,
        "setTimeout(() => { throw new Error('a') }, 1); \
         setTimeout(() => console.log('late'), 20); 'x'",
    );
    assert_eq!((done.exit_code, text(&done.stdout)), (Some(1), "x\nlate\n"));
    assert!(
        text(&done.stderr).contains("Error: a"),
        "{}",
        text(&done.stderr)
    );
    assert_eq!(out(&turn(&mut s, "1")), (Some(0), "1\n", ""));
    let done = turn(
        &mut s,
        "setTimeout(() => { throw 0 }, 1); \
         await new Promise((r) => setTimeout(() => r(5), 20))",
    );
    assert_eq!((done.exit_code, text(&done.stdout)), (Some(1), "5\n"));
    assert_eq!(out(&turn(&mut s, "2")), (Some(0), "2\n", ""));
}

#[test]
fn a_javascript_top_level_await_that_never_settles_ends_the_session() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    turn(
        &mut s,
        "let resolve; const p = new Promise((r) => { resolve = r })",
    );
    let done = turn(&mut s, "await p; console.log('resumed')");
    assert_eq!(
        out(&done),
        (
            Some(13),
            "",
            "wasiverse: the turn's top-level await never settled\n"
        )
    );
    assert_eq!(s.ended_reason(), Some(SessionEnd::Quit));
}

#[test]
fn javascript_process_exit_after_an_await_stops_the_turn_at_once() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    let done = turn(
        &mut s,
        "setTimeout(() => console.log('after'), 0); await null; process.exit(3)",
    );
    assert_eq!(out(&done), (Some(3), "", ""));
    assert_eq!(s.ended_reason(), Some(SessionEnd::Quit));
}

#[test]
fn a_javascript_rejection_is_reported_in_its_own_turn_whatever_another_handler_does() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    let done = turn(&mut s, "globalThis.p = Promise.reject(new Error('a'))");
    assert_eq!(done.exit_code, Some(1));
    let done = turn(
        &mut s,
        "Promise.reject(new Error('b')); p.catch(() => {}); 1",
    );
    assert_eq!(done.exit_code, Some(1));
    assert!(
        text(&done.stderr).contains("Error: b"),
        "{}",
        text(&done.stderr)
    );
}

#[test]
fn javascript_exit_code_is_the_bootstraps_own_and_a_getter_cannot_replace_it() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    let done = turn(
        &mut s,
        "Object.defineProperty(process, 'exitCode', { get() { process.exit(9) } })",
    );
    assert_eq!(done.exit_code, Some(1));
    assert!(
        text(&done.stderr).contains("TypeError"),
        "{}",
        text(&done.stderr)
    );
    assert_eq!(turn(&mut s, "process.exitCode = 7").exit_code, Some(7));
    assert_eq!(out(&turn(&mut s, "process.exitCode")), (Some(0), "0\n", ""));
    assert_eq!(s.ended_reason(), None);
}

#[test]
fn deep_javascript_recursion_is_a_range_error_and_the_session_lives() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    assert_eq!(
        out(&turn(
            &mut s,
            "function f() { return f() } try { f() } catch (e) { e.name }"
        )),
        (Some(0), "RangeError\n", "")
    );
    assert_eq!(out(&turn(&mut s, "1 + 1")), (Some(0), "2\n", ""));
}

#[test]
fn a_kept_math_random_draws_apart_in_two_sessions_from_one_snapshot() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let mut s = wv.open_session("js", SessionOptions::default()).unwrap();
    turn(&mut s, "const r = Math.random; r()");
    let image = s.snapshot().unwrap();
    let mut a = wv.open_session("js", from(&image)).unwrap();
    let mut b = wv.open_session("js", from(&image)).unwrap();
    let draw = "[r(), r()].join(' ')";
    assert_ne!(turn(&mut a, draw).stdout, turn(&mut b, draw).stdout);
}

#[test]
fn a_snapshot_copy_takes_typescript_by_the_name_it_is_opened_with() {
    let Some((_store, wv)) = front_door(&["js"]) else {
        return;
    };
    let typed = "const n: number = 6; n * 7";
    let mut js = wv.open_session("js", SessionOptions::default()).unwrap();
    turn(&mut js, "let base = 1");
    let from_js = js.snapshot().unwrap();
    let mut as_bun = wv.open_session("bun", from(&from_js)).unwrap();
    assert_eq!(out(&turn(&mut as_bun, typed)), (Some(0), "42\n", ""));

    let mut bun = wv.open_session("bun", SessionOptions::default()).unwrap();
    turn(&mut bun, "let base: number = 1");
    let from_bun = bun.snapshot().unwrap();
    let mut as_js = wv.open_session("js", from(&from_bun)).unwrap();
    assert_eq!(turn(&mut as_js, typed).exit_code, Some(1));
    assert_eq!(out(&turn(&mut as_js, "base + 1")), (Some(0), "2\n", ""));
}

/// A copy opened with its own environment, grants, and working folder sees those, not the ones
/// of the session the snapshot was taken in.
fn a_copy_sees_its_own_world(program: &str, read: &str) {
    let Some((_store, wv)) = front_door(&[program]) else {
        return;
    };
    let world = |who: &str| {
        let dir = TempDir::new().unwrap();
        std::fs::create_dir(dir.path().join("here")).unwrap();
        std::fs::write(dir.path().join("here").join("name.txt"), who).unwrap();
        let opts = SessionOptions {
            env: [("WHO".to_string(), who.to_string())].into(),
            grants: vec![Grant::read_only(dir.path(), "/work")],
            cwd: Some("/work/here".to_string()),
            ..SessionOptions::default()
        };
        (dir, opts)
    };
    let (_first, opts) = world("first");
    let mut s = wv.open_session(program, opts).unwrap();
    assert_eq!(out(&turn(&mut s, read)), (Some(0), "first first\n", ""));
    let image = s.snapshot().unwrap();
    let (_second, mut opts) = world("second");
    opts.snapshot = Some(image);
    let mut copy = wv.open_session(program, opts).unwrap();
    assert_eq!(
        out(&turn(&mut copy, read)),
        (Some(0), "second second\n", ""),
        "{program}"
    );
}

#[test]
fn a_snapshot_copy_sees_its_own_environment_grants_and_working_folder() {
    a_copy_sees_its_own_world(
        "js",
        "console.log(process.env.WHO, require('fs').readFileSync('name.txt', 'utf8'))",
    );
    a_copy_sees_its_own_world(
        "perl",
        "open my $f, '<', 'name.txt' or die $!; print qq($ENV{WHO} ), <$f>, qq(\\n)",
    );
}

#[test]
fn a_perl_snapshot_after_rand_starts_sessions_that_draw_apart() {
    let Some((_store, wv)) = front_door(&["perl"]) else {
        return;
    };
    let mut s = wv.open_session("perl", SessionOptions::default()).unwrap();
    turn(&mut s, "our $first = rand();");
    let image = s.snapshot().unwrap();
    let mut a = wv.open_session("perl", from(&image)).unwrap();
    let mut b = wv.open_session("perl", from(&image)).unwrap();
    let draw = "print rand(), qq( ), rand(), qq(\\n)";
    assert_ne!(turn(&mut a, draw).stdout, turn(&mut b, draw).stdout);
}

#[test]
fn a_perl_snapshot_is_refused_while_a_file_is_open() {
    let Some((_store, wv)) = front_door(&["perl"]) else {
        return;
    };
    let dir = TempDir::new().unwrap();
    std::fs::write(dir.path().join("x.txt"), "x\n").unwrap();
    let opts = SessionOptions {
        grants: vec![Grant::read_only(dir.path(), "/work")],
        ..SessionOptions::default()
    };
    let mut s = wv.open_session("perl", opts).unwrap();
    turn(&mut s, "open our $fh, '<', '/work/x.txt' or die $!;");
    let refused = s.snapshot().unwrap_err().to_string();
    assert!(refused.contains("open"), "{refused}");
    turn(&mut s, "close $fh;");
    s.snapshot().unwrap();
}

#[test]
fn a_perl_turn_reads_only_its_own_input_after_a_decoding_layer() {
    let Some((_store, wv)) = front_door(&["perl"]) else {
        return;
    };
    let s = wv.open_session("perl", SessionOptions::default()).unwrap();
    let mut big = b"first\n".to_vec();
    big.extend(std::iter::repeat_n(b'x', 50_000));
    big.extend(b"\nlast\n");
    let first = s
        .run(
            "binmode STDIN, ':encoding(UTF-8)'; my $l = <STDIN>; print $l",
            with_stdin(&big),
        )
        .unwrap();
    assert_eq!(out(&first), (Some(0), "first\n", ""));
    let second = s
        .run(
            "my $l = <STDIN>; print defined $l ? qq(got $l) : qq(eof\\n)",
            with_stdin(b"two\n"),
        )
        .unwrap();
    assert_eq!(out(&second), (Some(0), "got two\n", ""));
    let image = s.snapshot().unwrap();
    let mut copy = wv.open_session("perl", from(&image)).unwrap();
    assert_eq!(
        out(&turn(
            &mut copy,
            "print defined(<STDIN>) ? qq(left\\n) : qq(eof\\n)"
        )),
        (Some(0), "eof\n", "")
    );
}

/// A turn's fuel limit in a session opened with none stops the turn: the limit a caller sets is
/// the limit it gets.
#[test]
fn a_turns_fuel_limit_stops_it_in_a_session_opened_with_none() {
    let Some((_tmp, wv)) = front_door(&["js"]) else {
        return;
    };
    let s = wv.open_session("js", SessionOptions::default()).unwrap();
    let limited = TurnOptions {
        max_fuel: Some(Some(1_000_000)),
        timeout: Some(Some(std::time::Duration::from_secs(20))),
        ..TurnOptions::default()
    };
    let done = s.run("for (;;) {}", limited).unwrap();
    assert_eq!(done.stopped, Some(StopReason::OutOfFuel), "{done:?}");
}

#[test]
fn a_turn_with_no_output_limit_keeps_no_copy_cap_from_the_turn_before() {
    let Some((_store, wv)) = front_door(&["python"]) else {
        return;
    };
    let s = wv
        .open_session(
            "python",
            SessionOptions {
                results: wasiverse::results::Results::Values,
                ..SessionOptions::default()
            },
        )
        .unwrap();
    let small = TurnOptions {
        max_output_bytes: Some(Some(10)),
        ..TurnOptions::default()
    };
    s.run("1", small).unwrap();
    let unbounded = TurnOptions {
        max_output_bytes: Some(None),
        ..TurnOptions::default()
    };
    let done = s.run("display('a' * 5000)", unbounded).unwrap();
    assert_eq!(done.exit_code, Some(0), "{}", text(&done.stderr));
    assert_eq!(done.displays.len(), 1, "{}", text(&done.stdout));
    assert!(!done.displays_truncated);
}

/// The text of a display: its `text/plain`.
fn plain(display: &wasiverse::results::Display) -> &str {
    match display.get("text/plain") {
        Some(wasiverse::results::DisplayData::Text(t)) => t,
        other => panic!("no text/plain: {other:?}"),
    }
}

/// With no output limit, a value and a display larger than the limit on one host call are kept
/// whole, in a run and in a session's turn: lifting the output limit loses nothing.
#[test]
fn a_large_value_and_display_are_kept_with_no_output_limit() {
    let Some((_store, wv)) = front_door(&["python"]) else {
        return;
    };
    let unbounded = RunOptions {
        results: wasiverse::results::Results::Values,
        max_output_bytes: None,
        ..RunOptions::default()
    };
    let code = "display('y' * (3 << 20))\nprint('after')\n'x' * (3 << 20)";
    let done = wv.run("python", &["-c", code], unbounded).unwrap();
    // Measured, not shown: a display lost to standard output is megabytes long.
    let said = |done: &Completed| (done.exit_code, done.stdout.len(), done.stderr.len());
    assert_eq!(said(&done), (Some(0), 6, 0), "{}", done.displays_truncated);
    let value = done.value.as_ref().expect("the value is kept");
    assert_eq!(plain(value).len(), (3 << 20) + 2);
    assert_eq!(done.displays.len(), 1);
    assert_eq!(plain(&done.displays[0]).len(), (3 << 20) + 2);
    assert!(!done.displays_truncated);

    let s = wv
        .open_session(
            "python",
            SessionOptions {
                results: wasiverse::results::Results::Values,
                max_output_bytes: None,
                ..SessionOptions::default()
            },
        )
        .unwrap();
    let done = s.run(code, TurnOptions::default()).unwrap();
    assert_eq!(said(&done), (Some(0), 6, 0), "{}", done.displays_truncated);
    assert_eq!(
        done.value.as_ref().map(|v| plain(v).len()),
        Some((3 << 20) + 2)
    );
    assert_eq!(done.displays.len(), 1);
    assert!(!done.displays_truncated);
}
