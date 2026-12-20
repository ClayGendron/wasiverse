#![forbid(unsafe_code)]
//! A snapshot over a limit, the origin of a snapshot made from code, and the count of snapshots
//! made, each through the front door with a small program of the test's own.

use std::path::Path;
use std::sync::Mutex;
use tempfile::TempDir;
use wasiverse::{Cache, Error, SessionOptions, Snapshot, TurnOptions, Wasiverse, WasiverseOptions};
use wasiverse_manifest::sha256_hex;

/// The process counts snapshots in one counter, so the checks that make snapshots take turns.
static ONE_AT_A_TIME: Mutex<()> = Mutex::new(());

/// The session program the checks of a session's life share: any code but its commands is
/// written back.
fn life() -> Vec<u8> {
    let root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    wat::parse_file(root.join("crates/wasiverse-node/test/fixtures/session_life.wat")).unwrap()
}

/// A front door whose one program, `life`, has sessions and snapshots.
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
    Wasiverse::with_options(WasiverseOptions {
        store: Some(store.to_path_buf()),
        catalog: Some(wasiverse::Catalog::from_toml_str(&toml).unwrap()),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap()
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
    let wv = front_door(store.path());
    let made = wv
        .make_snapshot("life", "x", SessionOptions::default())
        .unwrap();
    let size = made.memory().len();
    let limit = size - 1;

    let start = SessionOptions {
        max_memory_bytes: Some(limit),
        snapshot: Some(made.clone()),
        ..SessionOptions::default()
    };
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
    let wv = front_door(store.path());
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
    let wv = front_door(store.path());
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
