#![forbid(unsafe_code)]
//! The names a reader of the crate's documentation reaches for first: the tool types at the
//! crate's root, a tool's arguments indexed as `serde_json` indexes, a tool value turned into a
//! `serde_json::Value`, one turn's limits set in one call each, and `?` on a file read in a
//! function that returns the crate's error, and a package as one line of text. A mount of the
//! reader's own is written from the crate's names alone: it reads every part of a file request
//! and makes each kind of reply a read-only mount makes. A snapshot is made, saved, loaded,
//! checked and read with the crate's names alone, and each refusal is the crate's error.

use std::error::Error as _;
use std::time::Duration;

use serde_json::json;

use wasiverse::tools::{self, Value};
use wasiverse::{
    AccessMode, DirEntry, DirPage, Errno, FdFlags, FileStat, FileType, FsError, FsReply, FsRequest,
    HandleFileProvider, OpenFlags, OpenedHandle, TimeSpec, WriteTarget,
};
use wasiverse::{Cache, Catalog, Grant, SessionOptions, Snapshot, SnapshotOrigin, Wasiverse};
use wasiverse::{DownloadedFile, WasiverseOptions};
use wasiverse::{Error, Gate, Tool, ToolCall, ToolOutcome, ToolRecord, TurnOptions};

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
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let module =
        wat::parse_file(root.join("crates/wasiverse-node/test/fixtures/session_program.wat"))
            .unwrap();
    let toml = format!(
        r#"schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "toy"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "toy 1.0"
tools = false
sessions = true
snapshots = true

[[programs.files]]
role = "reactor"
asset_name = "toy.wasm"
local_path = "toy/toy.wasm"
size_bytes = {size}
sha256 = "{sha}"
"#,
        size = module.len(),
        sha = wasiverse_catalog::sha256_hex(&module),
    );
    let dir = store.join("v0.1.0").join("toy");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("toy.wasm"), &module).unwrap();
    Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.to_path_buf());
        o.catalog = Some(Catalog::from_toml_str(&toml).unwrap());
        o.cache = Cache::Off;
        o
    })
    .unwrap()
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

/// Whether `T` is made from `L` by a public `From`: the first trait is chosen when `T: From<L>`
/// holds, and the second, one reference further away, when it does not.
struct Probe<T, L>(std::marker::PhantomData<(T, L)>);

trait MadeFrom {
    fn made_from(&self) -> bool {
        true
    }
}
impl<T: From<L>, L> MadeFrom for Probe<T, L> {}

trait NotMadeFrom {
    fn made_from(&self) -> bool {
        false
    }
}
impl<T, L> NotMadeFrom for &Probe<T, L> {}

/// The crate's own snapshot types are not made from the engine's or the store's by any public
/// conversion, so neither lower crate's type is part of this crate's surface.
#[test]
fn the_snapshot_types_name_no_lower_crates_type() {
    macro_rules! made_from {
        ($t:ty, $l:ty) => {
            (&Probe::<$t, $l>(std::marker::PhantomData)).made_from()
        };
    }
    type EngineOrigin = wasiverse_core::snapshot::SnapshotOrigin;
    type EngineSnapshot = wasiverse_core::snapshot::Snapshot;
    type StoreFile = wasiverse_store::DownloadedFile;
    assert!(!made_from!(SnapshotOrigin, &EngineOrigin));
    assert!(!made_from!(SnapshotOrigin, EngineOrigin));
    assert!(!made_from!(Snapshot, EngineSnapshot));
    assert!(!made_from!(DownloadedFile, StoreFile));
    assert!(!made_from!(DownloadedFile, &StoreFile));
    assert!(made_from!(String, &str));
}

/// A download answers with the crate's own record of each file it checked.
#[cfg(feature = "download")]
#[test]
fn a_download_answers_with_the_crates_own_file_record() {
    fn fields(file: &DownloadedFile) -> (&str, &str, &std::path::Path, &str, u64) {
        (
            &file.program,
            &file.role,
            &file.path,
            &file.sha256,
            file.size_bytes,
        )
    }
    let _: fn(&Wasiverse, &[&str]) -> Result<Vec<DownloadedFile>, Error> = Wasiverse::download;
    let _ = fields;
}
