#![forbid(unsafe_code)]
//! The names a reader of the crate's documentation reaches for first: the tool types at the
//! crate's root, a tool's arguments indexed as `serde_json` indexes, a tool value turned into a
//! `serde_json::Value`, one turn's limits set in one call each, and `?` on a file read in a
//! function that returns the crate's error, and a package as one line of text. A mount of the
//! reader's own is written from the crate's names alone: it reads every part of a file request
//! and makes each kind of reply a read-only mount makes. A snapshot is made, saved, loaded,
//! checked and read with the crate's names alone, and each refusal is the crate's error.
//!
//! A caller also tests its own provider with requests it builds, parses each ending word back to
//! its case, and holds the crate's types across threads.

mod common;

use std::error::Error as _;
use std::time::Duration;

use serde_json::json;

use wasiverse::results::{Display, DisplayData, Results};
use wasiverse::tools::{self, Value};
use wasiverse::tools::{RunningCalls, ToolBuilder};
use wasiverse::{
    AccessMode, DirEntry, DirPage, Errno, FdFlags, FileStat, FileType, FsError, FsReply, FsRequest,
    HandleFileProvider, OpenFlags, OpenedHandle, TimeSpec, WriteTarget,
};
use wasiverse::{
    Answer, Cache, CancelHandle, Catalog, Completed, Determinism, DownloadFrom, DownloadedFile,
    EngineError, EngineErrorKind, Entrypoint, Event, FileFault, FileRecord, Mount, MountSource,
    Next, OnHostCall, OnOutput, OutputChunk, OutputKeep, Package, Program, RefusedWrite, Root, Run,
    RunOptions, Session, SnapshotFrom, Stats, StoreError, WasiverseOptions,
};
use wasiverse::{Error, Gate, Tool, ToolCall, ToolOutcome, ToolRecord, TurnOptions};
use wasiverse::{Grant, SessionOptions, Snapshot, SnapshotOrigin, Wasiverse};
use wasiverse::{RefusedAt, RefusedCause, SessionEnd, ShutdownOutcome, StopReason, UnknownWord};

#[test]
fn the_tool_types_are_the_same_at_the_root_and_under_tools() {
    fn same<T>(_: Option<T>, _: Option<T>) {}
    same::<Tool>(None, None::<tools::Tool>);
    same::<Gate>(None, None::<tools::Gate>);
    same::<ToolCall>(None, None::<tools::ToolCall>);
    same::<ToolOutcome>(None, None::<tools::ToolOutcome>);
    same::<ToolRecord>(None, None::<tools::ToolRecord>);
    let tool = Tool::new(
        "echo",
        "Echo a word.",
        Value::parse(r#"{"type": "object", "properties": {"word": {"type": "string"}}}"#).unwrap(),
        |args| Ok(args["word"].clone()),
    )
    .unwrap();
    assert_eq!(tool.name(), "echo");
}

#[test]
fn a_value_indexes_by_key_and_by_position_and_finds_null_where_nothing_is() {
    let args = Value::parse(r#"{"region": "EMEA", "rows": [1, 2]}"#).unwrap();
    assert_eq!(args["region"].as_str(), Some("EMEA"));
    assert_eq!(args["rows"][1].as_i64(), Some(2));
    assert_eq!(args["missing"], Value::Null);
    assert_eq!(args["rows"][2], Value::Null);
    assert_eq!(args["region"][0], Value::Null);
    assert_eq!(args[0], Value::Null);
    assert_eq!(args["missing"]["deeper"], Value::Null);
}

#[test]
fn a_value_becomes_the_serde_json_value_the_protocol_would_write() {
    let value = Value::Object(vec![
        ("z".into(), Value::Int(1)),
        (
            "a".into(),
            Value::Array(vec![Value::Bool(true), Value::Null]),
        ),
        ("bytes".into(), Value::Bytes(b"hi".to_vec())),
        ("text".into(), Value::from("x")),
    ]);
    let json = serde_json::Value::from(value.clone());
    assert_eq!(json["z"], serde_json::json!(1));
    assert_eq!(json["a"], serde_json::json!([true, null]));
    assert_eq!(json["bytes"], serde_json::json!({"$bytes": "aGk="}));
    assert_eq!(json["text"], serde_json::json!("x"));
    // serde_json keeps an object's keys in its own order, so the round trip is compared there
    assert_eq!(serde_json::Value::from(Value::from(json.clone())), json);
    assert_eq!(
        serde_json::Value::from(Value::Float(f64::NAN)),
        serde_json::Value::Null
    );
    let wide = Value::BigInt("18446744073709551616".into());
    assert_eq!(
        serde_json::Value::from(wide),
        serde_json::json!(18446744073709551616.0)
    );
}

#[test]
fn a_turn_sets_or_lifts_each_limit_in_one_call() {
    let set = TurnOptions::default()
        .timeout(Duration::from_secs(5))
        .max_fuel(1_000)
        .max_output_bytes(64);
    assert_eq!(set.timeout, Some(Some(Duration::from_secs(5))));
    assert_eq!(set.max_fuel, Some(Some(1_000)));
    assert_eq!(set.max_output_bytes, Some(Some(64)));
    let lifted = TurnOptions::default()
        .no_timeout()
        .no_max_fuel()
        .no_max_output_bytes();
    assert_eq!(lifted.timeout, Some(None));
    assert_eq!(lifted.max_fuel, Some(None));
    assert_eq!(lifted.max_output_bytes, Some(None));
    let left = TurnOptions::default();
    assert_eq!(
        (left.timeout, left.max_fuel, left.max_output_bytes),
        (None, None, None)
    );
}

#[test]
fn a_file_read_in_a_function_that_returns_the_crates_error_takes_a_question_mark() {
    fn read(path: &std::path::Path) -> Result<Vec<u8>, Error> {
        Ok(std::fs::read(path)?)
    }
    let dir = tempfile::tempdir().unwrap();
    let err = read(&dir.path().join("missing.csv")).unwrap_err();
    let Error::Io(io) = &err else {
        panic!("not an I/O error: {err:?}");
    };
    assert_eq!(io.kind(), std::io::ErrorKind::NotFound);
    assert_eq!(err.to_string(), io.to_string());
    assert!(format!("{err:?}").ends_with("[Io]"));
    assert!(err.source().is_some());
}

/// A mount with one file, `hello.txt`, in its folder, written with this crate as its only
/// dependency.
struct OneFile;

const HELLO: &[u8] = b"hello\n";

fn stat(file_type: FileType, ino: u64, size: u64) -> FileStat {
    FileStat::new(file_type, ino, size, 0)
}

impl HandleFileProvider for OneFile {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        match request {
            FsRequest::StatPath { path, .. } if path.is_empty() => {
                Ok(FsReply::Stat(stat(FileType::Directory, 1, 0)))
            }
            FsRequest::StatPath { path, .. } if path == "hello.txt" => Ok(FsReply::Stat(stat(
                FileType::RegularFile,
                2,
                HELLO.len() as u64,
            ))),
            FsRequest::Open {
                path,
                open_flags:
                    OpenFlags {
                        create: false,
                        truncate: false,
                        ..
                    },
                access: AccessMode::ReadOnly,
                fd_flags: FdFlags { append: false, .. },
                ..
            } if path == "hello.txt" => Ok(FsReply::Opened(OpenedHandle::new(
                7,
                stat(FileType::RegularFile, 2, HELLO.len() as u64),
            ))),
            FsRequest::Open { .. } => Err(FsError::errno(Errno::Rofs)),
            FsRequest::ReadAt {
                handle: 7, offset, ..
            } => Ok(FsReply::Bytes(
                HELLO.get(offset as usize..).unwrap_or_default().to_vec(),
            )),
            FsRequest::ReaddirPage { cursor: None, .. } => Ok(FsReply::DirPage(DirPage::new(
                vec![DirEntry::new("hello.txt", FileType::RegularFile, 2)],
                None,
            ))),
            FsRequest::Write {
                target: WriteTarget::At(_) | WriteTarget::Append,
                ..
            } => Err(FsError::errno(Errno::Rofs)),
            FsRequest::SetTimes {
                atim: TimeSpec::Omit,
                mtim: TimeSpec::Omit,
                ..
            } => Ok(FsReply::Unit),
            FsRequest::SetTimes {
                atim: TimeSpec::Now | TimeSpec::TimestampNs(_) | TimeSpec::Omit,
                ..
            } => Err(FsError::errno(Errno::Rofs)),
            FsRequest::Close { .. } => Ok(FsReply::Unit),
            _ => Err(FsError::errno(Errno::NoSys)),
        }
    }
}

/// A request as the engine sends it. A provider answers requests and never builds one, so the
/// test reads each from the form it crosses to a binding in.
fn request(wire: serde_json::Value) -> FsRequest {
    serde_json::from_value(wire).expect("a request's wire form")
}

#[test]
fn a_mount_of_the_readers_own_is_written_from_the_crates_names_alone() {
    let mount = OneFile;
    let folder = mount.serve(request(
        json!({"StatPath": {"mount_id": 0, "path": "", "follow_symlinks": true}}),
    ));
    assert_eq!(folder, Ok(FsReply::Stat(stat(FileType::Directory, 1, 0))));
    let page = mount.serve(request(
        json!({"ReaddirPage": {"mount_id": 0, "handle": 1, "cursor": null, "max_entries": 16}}),
    ));
    let Ok(FsReply::DirPage(page)) = page else {
        panic!("not a page of entries: {page:?}");
    };
    assert_eq!(page.entries.len(), 1);
    assert_eq!(page.entries[0].name, "hello.txt");
    assert_eq!(page.next_cursor, None);
    let opened = mount.serve(request(json!({"Open": {
        "mount_id": 0,
        "path": "hello.txt",
        "folder_only": false,
        "follow_symlinks": true,
        "open_flags": OpenFlags::default(),
        "access": AccessMode::ReadOnly,
        "fd_flags": FdFlags::default(),
    }})));
    let Ok(FsReply::Opened(OpenedHandle { handle, stat, .. })) = opened else {
        panic!("not opened: {opened:?}");
    };
    assert_eq!((handle, stat.size), (7, 6));
    let read = mount.serve(request(
        json!({"ReadAt": {"mount_id": 0, "handle": handle, "offset": 2, "max_bytes": 64}}),
    ));
    assert_eq!(read, Ok(FsReply::Bytes(b"llo\n".to_vec())));
    let written = mount.serve(request(json!({"Write": {
        "mount_id": 0,
        "handle": handle,
        "target": WriteTarget::Append,
        "data": b"x".to_vec(),
    }})));
    assert_eq!(written.unwrap_err().errno, Errno::Rofs);
    let touched = mount.serve(request(json!({"SetTimes": {
        "mount_id": 0,
        "path": "hello.txt",
        "handle": null,
        "follow_symlinks": true,
        "atim": TimeSpec::Now,
        "mtim": TimeSpec::Omit,
    }})));
    assert_eq!(touched.unwrap_err().errno, Errno::Rofs);
}

/// A front door over `store` whose catalog holds one program, `toy`, a reactor with sessions
/// and snapshots, in the store.
fn toy_door(store: &std::path::Path) -> Wasiverse {
    let module = common::node_fixture("session_program.wat");
    common::install(store, "toy", &module);
    let flags = "tools = false\nsessions = true\nsnapshots = true";
    let program = common::program_toml("toy", flags, "reactor", &module);
    common::catalog_door(store, &[program])
}

#[test]
fn a_snapshots_life_is_written_from_the_crates_names_alone() {
    let store = tempfile::tempdir().unwrap();
    let wv = toy_door(store.path());
    let session = wv.open_session("toy", SessionOptions::default()).unwrap();
    session.run("one;", TurnOptions::default()).unwrap();
    let made: Snapshot = session.snapshot().unwrap();
    let origin: &SnapshotOrigin = made.origin();
    assert_eq!(
        (origin.program.as_str(), origin.made_from.as_str()),
        ("toy", "session")
    );
    assert_eq!(origin.memory_bytes, made.memory().len());
    assert!(origin.sandbox_paths.iter().all(|p| p.starts_with('/')));

    let folder = tempfile::tempdir().unwrap();
    let path = folder.path().join("toy.snap");
    let saved: Result<(), Error> = made.save(&path);
    saved.unwrap();
    let loaded: Result<Snapshot, Error> = Snapshot::load(&path);
    let loaded = loaded.unwrap();
    assert_eq!(loaded.origin(), made.origin());
    assert_eq!(loaded.memory(), made.memory());
    let checked: Result<(), Error> = wv.check_snapshot(&loaded);
    checked.unwrap();
    std::fs::write(&path, b"not a snapshot\n").unwrap();
    let damaged: Error = Snapshot::load(&path).unwrap_err();
    let Error::SnapshotMismatch { reason, .. } = &damaged else {
        panic!("not a mismatch: {damaged:?}");
    };
    assert_eq!(reason, "file is not a valid snapshot (bad magic header)");
    let nowhere: Error = made.save(std::path::Path::new("/")).unwrap_err();
    assert_eq!(nowhere.code(), "SNAPSHOT_MISMATCH");

    let writable = tempfile::tempdir().unwrap();
    let grants = vec![Grant::writable(writable.path(), "/out")];
    let writer = wv.open_session("toy", {
        let mut o = SessionOptions::default();
        o.grants = grants;
        o
    });
    let _writer = writer.unwrap();
    let refused: Error = made.save(&writable.path().join("toy.snap")).unwrap_err();
    assert_eq!(refused.code(), "INVALID_GRANT");
    assert_eq!(
        refused.to_string(),
        format!(
            "invalid grant or mount configuration: snapshot folder '{}' overlaps a writable grant \
             in use",
            writable.path().display()
        )
    );
}

/// A caller builds every kind of request to test its own provider. Each is checked whole, by the
/// form it crosses to a binding in, and by the name of its kind.
#[test]
fn a_constructor_for_every_kind_of_request_sets_each_field() {
    let mut open_flags = OpenFlags::default();
    open_flags.create = true;
    let mut fd_flags = FdFlags::default();
    fd_flags.append = true;
    let read_write = AccessMode::ReadWrite;
    let append = WriteTarget::At(9);
    let at_7 = TimeSpec::TimestampNs(7);
    let cases = [
        (
            FsRequest::open(1, "a.txt", true, false, open_flags, read_write, fd_flags),
            "open",
            json!({"Open": {"mount_id": 1, "path": "a.txt", "folder_only": true,
                "follow_symlinks": false, "open_flags": open_flags, "access": read_write,
                "fd_flags": fd_flags}}),
        ),
        (
            FsRequest::read_at(2, 3, 4, 5),
            "read_at",
            json!({"ReadAt": {"mount_id": 2, "handle": 3, "offset": 4, "max_bytes": 5}}),
        ),
        (
            FsRequest::write(2, 3, append, b"bytes"),
            "write",
            json!({"Write": {"mount_id": 2, "handle": 3, "target": append,
                "data": b"bytes".to_vec()}}),
        ),
        (
            FsRequest::set_size(2, 3, 10),
            "set_size",
            json!({"SetSize": {"mount_id": 2, "handle": 3, "size": 10}}),
        ),
        (
            FsRequest::set_flags(2, 3, fd_flags),
            "set_flags",
            json!({"SetFlags": {"mount_id": 2, "handle": 3, "fd_flags": fd_flags}}),
        ),
        (
            FsRequest::stat_handle(2, 3),
            "stat_handle",
            json!({"StatHandle": {"mount_id": 2, "handle": 3}}),
        ),
        (
            FsRequest::sync(2, 3, true),
            "sync",
            json!({"Sync": {"mount_id": 2, "handle": 3, "data_only": true}}),
        ),
        (
            FsRequest::close(2, 3, true),
            "close",
            json!({"Close": {"mount_id": 2, "handle": 3, "commit": true}}),
        ),
        (
            FsRequest::readdir_page(2, 3, Some("next".to_string()), 64),
            "readdir_page",
            json!({"ReaddirPage": {"mount_id": 2, "handle": 3, "cursor": "next",
                "max_entries": 64}}),
        ),
        (
            FsRequest::stat_path(4, "b", true),
            "stat_path",
            json!({"StatPath": {"mount_id": 4, "path": "b", "follow_symlinks": true}}),
        ),
        (
            FsRequest::mkdir(4, "dir"),
            "mkdir",
            json!({"Mkdir": {"mount_id": 4, "path": "dir"}}),
        ),
        (
            FsRequest::remove(4, "gone.txt"),
            "remove",
            json!({"Remove": {"mount_id": 4, "path": "gone.txt"}}),
        ),
        (
            FsRequest::rmdir(4, "empty"),
            "rmdir",
            json!({"Rmdir": {"mount_id": 4, "path": "empty"}}),
        ),
        (
            FsRequest::rename(4, "old", "new"),
            "rename",
            json!({"Rename": {"mount_id": 4, "old_path": "old", "new_path": "new"}}),
        ),
        (
            FsRequest::set_times(4, Some("t".to_string()), None, false, TimeSpec::Now, at_7),
            "set_times",
            json!({"SetTimes": {"mount_id": 4, "path": "t", "handle": null,
                "follow_symlinks": false, "atim": TimeSpec::Now, "mtim": at_7}}),
        ),
        (
            FsRequest::set_times(4, None, Some(3), true, TimeSpec::Omit, TimeSpec::Now),
            "set_times",
            json!({"SetTimes": {"mount_id": 4, "path": null, "handle": 3,
                "follow_symlinks": true, "atim": TimeSpec::Omit, "mtim": TimeSpec::Now}}),
        ),
        (
            FsRequest::readlink(4, "l"),
            "readlink",
            json!({"Readlink": {"mount_id": 4, "path": "l"}}),
        ),
        (
            FsRequest::symlink(4, "target", "l"),
            "symlink",
            json!({"Symlink": {"mount_id": 4, "target": "target", "link_path": "l"}}),
        ),
        (
            FsRequest::link(4, "a", "b", true),
            "link",
            json!({"Link": {"mount_id": 4, "old_path": "a", "new_path": "b",
                "follow_symlinks": true}}),
        ),
    ];
    for (request, name, wire) in cases {
        assert_eq!(request.method_name(), name);
        assert_eq!(serde_json::to_value(&request).unwrap(), wire, "{name}");
    }
}

/// A trap is made by the library, as the program stops, and a caller only reads it: the arm that
/// names it ends with `..`, so its fields can grow.
#[test]
fn a_case_that_carries_text_is_not_a_word() {
    let wasm = common::fixture("trap_unreachable.wat");
    let done = common::front_door()
        .run_wasm(&wasm, &["trap"], RunOptions::default())
        .unwrap();
    let stop = done.stopped.expect("the trap stopped the program");
    let message = match &stop {
        StopReason::Trap { message, .. } => message.clone(),
        other => panic!("not a trap: {other:?}"),
    };
    assert_eq!(message, "wasm `unreachable` instruction executed");
    assert_eq!(stop.as_str(), message);
    assert_eq!(stop.to_string(), message);
    assert!(!StopReason::ALL.contains(&stop));
    let carried = SessionEnd::Stopped(stop);
    assert_eq!(carried.as_str(), message);
    assert_eq!(carried.to_string(), message);
    assert!(!SessionEnd::ALL.contains(&carried));
}

/// Each word parses back to the case that gave it, and to that case alone.
fn round_trips<T>(all: &[T], word: impl Fn(&T) -> &str)
where
    T: std::str::FromStr<Err = UnknownWord> + PartialEq + std::fmt::Debug,
{
    for case in all {
        assert_eq!(word(case).parse::<T>().as_ref(), Ok(case), "{case:?}");
    }
}

/// `text` is no word of `set`, and the refusal names both.
fn refused<T>(set: &str, text: &str)
where
    T: std::str::FromStr<Err = UnknownWord> + std::fmt::Debug,
{
    let err = text.parse::<T>().unwrap_err();
    assert_eq!((err.set, err.word.as_str()), (set, text));
    assert_eq!(err.to_string(), format!("{text:?} is not a word of {set}"));
}

#[test]
fn each_word_parses_back_to_its_case() {
    round_trips(StopReason::ALL, StopReason::as_str);
    round_trips(SessionEnd::ALL, SessionEnd::as_str);
    round_trips(ShutdownOutcome::ALL, ShutdownOutcome::as_str);
    round_trips(RefusedAt::ALL, RefusedAt::as_str);
    round_trips(RefusedCause::ALL, RefusedCause::as_str);
    // A session stopped with a turn gives the stop's word, and that word parses back to it.
    let stopped: Vec<SessionEnd> = StopReason::ALL
        .iter()
        .cloned()
        .map(SessionEnd::Stopped)
        .collect();
    round_trips(&stopped, SessionEnd::as_str);
}

#[test]
fn any_other_text_is_refused_by_name() {
    for text in ["", "bogus", "Timeout", " timeout", "exited"] {
        refused::<StopReason>("StopReason", text);
        refused::<SessionEnd>("SessionEnd", text);
        refused::<ShutdownOutcome>("ShutdownOutcome", text);
        refused::<RefusedAt>("RefusedAt", text);
        refused::<RefusedCause>("RefusedCause", text);
    }
    // The text a trap or a working directory carries can be anything, so it is not parsed.
    refused::<StopReason>("StopReason", "stack overflow");
    refused::<SessionEnd>("SessionEnd", "stack overflow");
    let line = "wasiverse: cannot enter working directory /work/nowhere: No such file or directory";
    refused::<SessionEnd>("SessionEnd", line);
    // A set's word is none of another's.
    refused::<StopReason>("StopReason", "closed");
    refused::<ShutdownOutcome>("ShutdownOutcome", "timeout");
}

fn shared<T: Send + Sync>() {}

fn moved<T: Send>() {}

/// A run holds the program's work in progress, which one thread steps at a time: it moves to
/// another thread, and is not shared. The crate's docs hold that it is not `Sync`.
#[test]
fn a_run_moves_between_threads() {
    moved::<Run>();
}

#[test]
fn what_a_caller_holds_across_threads_may_be_shared() {
    shared::<Wasiverse>();
    shared::<Session>();
    shared::<Snapshot>();
    shared::<Catalog>();
    shared::<CancelHandle>();
    shared::<Tool>();
    shared::<Gate>();
    shared::<OnOutput>();
    shared::<OnHostCall>();
    shared::<RunningCalls>();
    shared::<ToolBuilder>();
}

#[test]
fn options_results_and_errors_may_be_shared() {
    shared::<WasiverseOptions>();
    shared::<RunOptions>();
    shared::<SessionOptions>();
    shared::<TurnOptions>();
    shared::<Determinism>();
    shared::<Grant>();
    shared::<Mount>();
    shared::<MountSource>();
    shared::<Root>();
    shared::<Cache>();
    shared::<SnapshotFrom>();
    shared::<DownloadFrom<'static>>();
    shared::<Entrypoint>();
    shared::<OutputKeep>();
    shared::<Results>();
    shared::<Completed>();
    shared::<Stats>();
    shared::<OutputChunk>();
    shared::<Display>();
    shared::<DisplayData>();
    shared::<ToolCall>();
    shared::<ToolOutcome>();
    shared::<ToolRecord>();
    shared::<Value>();
    shared::<Event>();
    shared::<Answer>();
    shared::<Next>();
    shared::<Program>();
    shared::<Package>();
    shared::<DownloadedFile>();
    shared::<SnapshotOrigin>();
    shared::<Error>();
    shared::<EngineError>();
    shared::<EngineErrorKind>();
    shared::<wasiverse::Feature>();
    shared::<wasiverse::KnownNames>();
    shared::<wasiverse::OutputStream>();
    shared::<wasiverse::PrepareStep>();
    shared::<wasiverse::SnapshotOutput>();
    shared::<wasiverse::SnapshotUse>();
    shared::<StoreError>();
}

#[test]
fn the_file_types_may_be_shared() {
    shared::<FsRequest>();
    shared::<FsReply>();
    shared::<FsError>();
    shared::<Errno>();
    shared::<FileRecord>();
    shared::<FileFault>();
    shared::<RefusedWrite>();
    shared::<wasiverse::RefusedAt>();
    shared::<wasiverse::RefusedCause>();
    shared::<wasiverse::StopReason>();
    shared::<wasiverse::SessionEnd>();
    shared::<wasiverse::ShutdownOutcome>();
    shared::<wasiverse::UnknownWord>();
    shared::<AccessMode>();
    shared::<DirEntry>();
    shared::<DirPage>();
    shared::<FdFlags>();
    shared::<FileStat>();
    shared::<FileType>();
    shared::<OpenFlags>();
    shared::<OpenedHandle>();
    shared::<TimeSpec>();
    shared::<WriteTarget>();
}
