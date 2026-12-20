//! A memory mount's names and the bytes it may hold. The rows of `conformance/memory_sources.json` and the programs
//! `memory_budget.wat` and `read_named.wat` are the same ones the Python and Node checks use.

use crate::lower::memory_names;
use crate::{
    Cache, Catalog, Error, Mount, MountSource, RunOptions, SessionOptions, TurnOptions, Wasiverse,
    WasiverseOptions,
};
use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use tempfile::TempDir;

const ROWS: &str = include_str!("../../../conformance/memory_sources.json");

/// A row's files and folders as a memory mount holds them: a folder is a key that ends in `/`
/// and holds no bytes.
fn row_files(row: &serde_json::Value) -> BTreeMap<String, Vec<u8>> {
    let mut files = BTreeMap::new();
    for (key, text) in row["files"].as_object().unwrap() {
        files.insert(key.clone(), text.as_str().unwrap().as_bytes().to_vec());
    }
    for dir in row["dirs"].as_array().unwrap() {
        let dir = dir.as_str().unwrap();
        let key = if dir.ends_with('/') {
            dir.to_string()
        } else {
            format!("{dir}/")
        };
        files.insert(key, Vec::new());
    }
    files
}

fn strings(v: &serde_json::Value) -> BTreeSet<String> {
    match v {
        serde_json::Value::Object(map) => map.keys().cloned().collect(),
        _ => v
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s.as_str().unwrap().to_string())
            .collect(),
    }
}

/// The program that opens the file its argument names in `/m` and writes its bytes, or exits
/// with the errno.
fn read_named() -> Vec<u8> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../wasiverse-node/test/fixtures/read_named.wat");
    wat::parse_file(path).unwrap()
}

#[test]
fn each_row_holds_or_is_refused_by_name() {
    let doc: serde_json::Value = serde_json::from_str(ROWS).unwrap();
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path(), None);
    let wasm = read_named();
    for row in doc["rows"].as_array().unwrap() {
        let id = row["id"].as_str().unwrap();
        // A row spelt with escapes holds a lone surrogate, which a Rust string cannot hold.
        if row.get("escaped").is_some() {
            continue;
        }
        let files = row_files(row);
        let held = memory_names(&files);
        let at = row["at"].as_str().unwrap_or("/m");
        let mount = || vec![Mount::read_only(MountSource::Memory(files.clone()), at)];
        if let Some(words) = row.get("refused") {
            assert_eq!(held.unwrap_err(), words.as_str().unwrap(), "{id}");
            continue;
        }
        let (kept_files, kept_dirs) = held.unwrap();
        if let Some(words) = row.get("refused_at_start") {
            match wv.run_wasm(
                &wasm,
                &["read"],
                RunOptions {
                    mounts: mount(),
                    ..RunOptions::default()
                },
            ) {
                Err(Error::Invalid { message, .. }) => {
                    assert_eq!(message, words.as_str().unwrap(), "{id}")
                }
                other => panic!("{id}: not refused as invalid: {other:?}"),
            }
            continue;
        }
        assert_eq!(kept_files, strings(&row["keeps"]["files"]), "{id}");
        assert_eq!(kept_dirs, strings(&row["keeps"]["dirs"]), "{id}");
        for (name, text) in row
            .get("opens")
            .and_then(|o| o.as_object())
            .into_iter()
            .flatten()
        {
            let opts = RunOptions {
                mounts: mount(),
                ..RunOptions::default()
            };
            let done = wv.run_wasm(&wasm, &["read", name], opts).unwrap();
            assert_eq!(done.exit_code, Some(0), "{id}");
            assert_eq!(done.stdout, text.as_str().unwrap().as_bytes(), "{id}");
        }
    }
}

fn memory(files: &[(&str, usize)], at: &str, writable: bool) -> Mount {
    let source = MountSource::Memory(
        files
            .iter()
            .map(|(name, len)| (name.to_string(), vec![b'x'; *len]))
            .collect(),
    );
    if writable {
        Mount::writable(source, at)
    } else {
        Mount::read_only(source, at)
    }
}

/// The shared program that sets the sizes of files in `/m` and writes each errno as a byte.
fn program() -> Vec<u8> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../wasiverse-node/test/fixtures/memory_budget.wat");
    wat::parse_file(path).unwrap()
}

const LIMIT: usize = 1000;
const EFBIG: u8 = 22;
/// A read-only mount refuses a create with EPERM.
const EPERM: u8 = 63;
/// A zip file the mounts have no room to hold is not opened, with ENOMEM.
const ENOMEM: u8 = 48;

fn front_door(store: &std::path::Path, catalog: Option<Catalog>) -> Wasiverse {
    Wasiverse::with_options(WasiverseOptions {
        store: Some(store.to_path_buf()),
        catalog,
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap()
}

fn options(mounts: Vec<Mount>) -> RunOptions {
    RunOptions {
        mounts,
        max_staged_bytes: Some(LIMIT),
        ..RunOptions::default()
    }
}

/// The errnos the program writes for `script`.
fn run(wv: &Wasiverse, script: &str, mounts: Vec<Mount>) -> Vec<u8> {
    let done = wv
        .run_wasm(&program(), &["staged", script], options(mounts))
        .unwrap();
    assert_eq!(
        done.exit_code,
        Some(0),
        "{}",
        String::from_utf8_lossy(&done.stderr)
    );
    done.stdout
}

/// The words of the refusal of `mounts`, made before the bytes are read as a module.
fn refused(wv: &Wasiverse, mounts: Vec<Mount>) -> String {
    match wv.run_wasm(b"not wasm", &["staged"], options(mounts)) {
        Err(Error::Invalid { message, .. }) => message,
        other => panic!("not refused as invalid: {other:?}"),
    }
}

#[test]
fn a_name_the_mount_would_lose_is_refused_before_the_run() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path(), None);
    assert_eq!(
        refused(&wv, vec![memory(&[("a//b", 1)], "/m", false)]),
        r#"mounts[0]: memory file "a//b" has an empty part"#
    );
}

#[test]
fn a_write_past_the_limit_fails_with_efbig() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path(), None);
    assert_eq!(run(&wv, "a6b6", vec![memory(&[], "/m", true)]), [0, EFBIG]);
}

#[test]
fn starting_files_at_the_limit_are_taken_and_leave_no_room() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path(), None);
    for (writable, errno) in [(true, EFBIG), (false, EPERM)] {
        let mounts = vec![memory(&[("s", LIMIT)], "/m", writable)];
        assert_eq!(run(&wv, "a1", mounts), [errno], "{writable}");
    }
}

#[test]
fn starting_files_past_the_limit_are_refused_before_the_run() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path(), None);
    for writable in [true, false] {
        assert_eq!(
            refused(&wv, vec![memory(&[("s", LIMIT + 1)], "/m", writable)]),
            "mounts[0] at '/m': its starting files hold 1001 bytes, more than the 1000 that \
             max_staged_bytes allows"
        );
    }
}

#[test]
fn two_memory_mounts_share_the_limit() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path(), None);
    let half = LIMIT / 2;
    let both = vec![
        memory(&[("s", half)], "/m", true),
        memory(&[("s", half)], "/n", true),
    ];
    assert_eq!(run(&wv, "", both), Vec::<u8>::new());
    let over = vec![
        memory(&[("s", half)], "/m", false),
        memory(&[("s", half + 1)], "/n", true),
    ];
    assert_eq!(
        refused(&wv, over),
        "mounts[1] at '/n': its starting files hold 501 bytes, and 1001 with those of the \
         memory mounts before it, more than the 1000 that max_staged_bytes allows"
    );
    // The program's writes to one mount leave less room in the other.
    for (script, errno) in [("a6", 0), ("a7", EFBIG)] {
        let mounts = vec![memory(&[("s", 400)], "/n", true), memory(&[], "/m", true)];
        assert_eq!(run(&wv, script, mounts), [errno], "{script}");
    }
}

#[test]
fn a_session_holds_its_writes_to_the_limit_across_turns() {
    let wasm = program();
    let toml = format!(
        r#"schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "staged"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "staged 1.0"
tools = false
sessions = true
snapshots = false

[[programs.files]]
role = "reactor"
asset_name = "staged.wasm"
local_path = "staged/staged.wasm"
size_bytes = {size}
sha256 = "{sha}"
"#,
        size = wasm.len(),
        sha = wasiverse_catalog::sha256_hex(&wasm),
    );
    let store = TempDir::new().unwrap();
    let dir = store.path().join("v0.1.0").join("staged");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("staged.wasm"), &wasm).unwrap();
    let wv = front_door(store.path(), Some(Catalog::from_toml_str(&toml).unwrap()));
    let opts = |mounts| SessionOptions {
        mounts,
        max_staged_bytes: Some(LIMIT),
        ..SessionOptions::default()
    };
    let session = wv
        .open_session("staged", opts(vec![memory(&[], "/m", true)]))
        .unwrap();
    let turns: Vec<Vec<u8>> = ["a6", "b6", "a0", "b6"]
        .iter()
        .map(|script| session.run(script, TurnOptions::default()).unwrap().stdout)
        .collect();
    session.close();
    // The second turn finds the first's 600 bytes still held, and the room comes back when the
    // third turn empties the file.
    assert_eq!(turns, [vec![0], vec![EFBIG], vec![0], vec![0]]);
    match wv.open_session(
        "staged",
        opts(vec![memory(&[("s", LIMIT + 1)], "/m", true)]),
    ) {
        Err(Error::Invalid { message, .. }) => assert_eq!(
            message,
            "mounts[0] at '/m': its starting files hold 1001 bytes, more than the 1000 that \
             max_staged_bytes allows"
        ),
        other => panic!("not refused as invalid: {:?}", other.map(|_| ())),
    }
}

/// A zip archive at `path` of one compressed file, `z`, of `len` bytes.
fn zip_of_one(path: &std::path::Path, len: usize) {
    use std::io::Write;
    let mut w = zip::ZipWriter::new(std::fs::File::create(path).unwrap());
    let deflated = zip::write::SimpleFileOptions::default()
        .compression_method(zip::CompressionMethod::Deflated);
    w.start_file("z", deflated).unwrap();
    w.write_all(&vec![b'x'; len]).unwrap();
    w.finish().unwrap();
}

#[test]
fn a_zip_mounts_open_file_shares_the_limit_and_one_with_no_room_is_recorded() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path(), None);
    let zip = store.path().join("one.zip");
    zip_of_one(&zip, 300);
    let mounts = |start| {
        vec![
            Mount::read_only(MountSource::Zip(zip.clone()), "/m"),
            memory(&[("s", start)], "/n", true),
        ]
    };
    // A compressed file is held whole while it is open, so it needs room for its 300 bytes.
    let done = wv
        .run_wasm(&read_named(), &["read", "z"], options(mounts(LIMIT - 300)))
        .unwrap();
    assert_eq!((done.exit_code, done.stdout.len()), (Some(0), 300));
    assert!(done.files.faults.is_empty(), "{:?}", done.files.faults);
    // With one byte less room, the program's open fails, and the caller reads why in the record.
    let done = wv
        .run_wasm(&read_named(), &["read", "z"], options(mounts(LIMIT - 299)))
        .unwrap();
    assert_eq!(done.exit_code, Some(ENOMEM));
    let faults: Vec<_> = done
        .files
        .faults
        .iter()
        .map(|f| (f.method.as_str(), f.path.as_str(), f.error.as_str()))
        .collect();
    assert_eq!(
        faults,
        [(
            "open",
            "/m/z",
            "no room to hold its 300 bytes: the mounts held in memory hold 701 of the 1000 \
             bytes they may"
        )]
    );
}
