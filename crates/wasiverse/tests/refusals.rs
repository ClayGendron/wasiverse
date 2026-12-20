#![forbid(unsafe_code)]
//! A call that is wrong in its arguments is refused before the front door reads a file of the
//! store, makes a folder, builds an engine or loads a module, whichever entry made it. Each
//! refusal is checked for its code and its words. Those a store with no file of the program would
//! otherwise answer "not installed", and those a later step would answer with an engine failure,
//! show the refusal comes first.
//!
//! The stand-in catalog holds `toy` (sessions and snapshots), `plain` (a command with neither),
//! both in the store, and `quiet` (sessions alone) and `bare` (neither), whose files the store
//! does not hold. Python is the built-in catalog's, over an empty store.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::Duration;
use tempfile::TempDir;
use wasiverse::{Cache, WasiverseOptions};
use wasiverse::{Entrypoint, Error, Grant, Mount, MountSource, Root};
use wasiverse::{RunOptions, SessionOptions, Snapshot, TurnOptions, Wasiverse};
use wasiverse_catalog::sha256_hex;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
}

fn reactor() -> Vec<u8> {
    let path = repo_root().join("crates/wasiverse-node/test/fixtures/session_program.wat");
    wat::parse_file(path).unwrap()
}

fn command() -> Vec<u8> {
    wat::parse_str(r#"(module (memory (export "memory") 1) (func (export "_start")))"#).unwrap()
}

fn entry(name: &str, sessions: bool, snapshots: bool, role: &str, bytes: &[u8]) -> String {
    format!(
        r#"
[[programs]]
name = "{name}"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "{name} 1.0"
tools = false
sessions = {sessions}
snapshots = {snapshots}

[[programs.files]]
role = "{role}"
asset_name = "{name}.wasm"
local_path = "{name}/{name}.wasm"
size_bytes = {size}
sha256 = "{sha}"
"#,
        size = bytes.len(),
        sha = sha256_hex(bytes),
    )
}

/// A front door over `store` with the stand-in catalog; only `toy` and `plain` are in the store.
fn door(store: &Path) -> Wasiverse {
    let (reactor, command) = (reactor(), command());
    let mut toml = String::from(
        "schema_version = 1\nrelease_tag = \"v0.1.0\"\nwasmtime_version = \"51.0\"\n\
         base_url = \"https://example.invalid\"\n",
    );
    toml.push_str(&entry("toy", true, true, "reactor", &reactor));
    toml.push_str(&entry("plain", false, false, "plain", &command));
    toml.push_str(&entry("quiet", true, false, "reactor", &reactor));
    toml.push_str(&entry("bare", false, false, "plain", &command));
    for (name, bytes) in [("toy", &reactor), ("plain", &command)] {
        let dir = store.join("v0.1.0").join(name);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(format!("{name}.wasm")), bytes).unwrap();
    }
    Wasiverse::with_options(WasiverseOptions {
        store: Some(store.to_path_buf()),
        catalog: Some(wasiverse::Catalog::from_toml_str(&toml).unwrap()),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap()
}

/// A front door with the built-in catalog over an empty store: no program is installed.
fn empty_door(store: &Path) -> Wasiverse {
    Wasiverse::with_options(WasiverseOptions {
        store: Some(store.to_path_buf()),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap()
}

/// An error's code and words.
fn said(err: Error) -> (&'static str, String) {
    (err.code(), err.to_string())
}

fn refused<T>(result: Result<T, Error>) -> (&'static str, String) {
    match result {
        Ok(_) => ("accepted", String::new()),
        Err(err) => said(err),
    }
}

fn invalid(words: &str) -> (&'static str, String) {
    ("INVALID", words.to_string())
}

fn invalid_grant(words: &str) -> (&'static str, String) {
    ("INVALID_GRANT", words.to_string())
}

/// A mount of a zip the host does not hold: lowering it would fail on reading the file.
fn missing_zip(at: &str) -> Mount {
    Mount {
        sandbox_path: at.to_string(),
        writable: false,
        source: MountSource::Zip(PathBuf::from("/no/such/folder/files.zip")),
    }
}

fn memory_mount(at: &str) -> Mount {
    Mount {
        sandbox_path: at.to_string(),
        writable: false,
        source: MountSource::Memory(BTreeMap::new()),
    }
}

/// The run of `plain` and of a module that is not WebAssembly with `opts`: a catalog program
/// in the store, and bytes that would fail if the front door compiled them.
fn run_both(wv: &Wasiverse, opts: RunOptions) -> [(&'static str, String); 2] {
    [
        refused(wv.run("plain", &[], opts.clone())),
        refused(wv.run_wasm(b"not a module", &["mine"], opts)),
    ]
}

fn grants(list: &[(&Path, &str)]) -> RunOptions {
    RunOptions {
        grants: list
            .iter()
            .map(|(host, at)| Grant::read_only(*host, *at))
            .collect(),
        ..RunOptions::default()
    }
}

#[test]
fn a_grant_is_refused_by_its_sandbox_path_before_the_module_is_read() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let host = TempDir::new().unwrap();
    let h = host.path();
    for (opts, words) in [
        (
            grants(&[(h, "lib")]),
            "grants[0]: sandbox_path must be absolute, got 'lib'",
        ),
        (grants(&[(h, "/")]), "grants[0]: '/' is reserved for root"),
        (
            grants(&[(h, "/a/../b")]),
            "grants[0]: invalid path '/a/../b'",
        ),
        (grants(&[(h, "/a//b")]), "grants[0]: invalid path '/a//b'"),
        (grants(&[(h, "/a/.")]), "grants[0]: invalid path '/a/.'"),
        (grants(&[(h, "/a/")]), "grants[0]: invalid path '/a/'"),
        (
            grants(&[(h, "/data"), (h, "/data")]),
            "grants[1]: '/data' is already granted by grants[0]",
        ),
    ] {
        assert_eq!(run_both(&wv, opts), [invalid(words), invalid(words)]);
    }
    let empty = grants(&[(Path::new(""), "/data")]);
    let words = "grants[0]: the host path is empty";
    assert_eq!(
        run_both(&wv, empty),
        [invalid_grant(words), invalid_grant(words)]
    );
}

#[test]
fn a_mount_is_refused_by_its_sandbox_path_and_the_root_by_its_path() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let host = TempDir::new().unwrap();
    let mounts = |list: Vec<Mount>, root: Option<Root>| RunOptions {
        grants: vec![Grant::read_only(host.path(), "/data")],
        mounts: list,
        root,
        ..RunOptions::default()
    };
    for (opts, words) in [
        (
            mounts(vec![memory_mount("/a/./b")], None),
            "mounts[0]: invalid path '/a/./b'",
        ),
        (
            mounts(vec![memory_mount("/a/b/")], None),
            "mounts[0]: invalid path '/a/b/'",
        ),
        (
            mounts(vec![memory_mount("/")], Some(Root::Private)),
            "mounts[0]: a mount at '/' serves the whole filesystem and cannot be combined with \
             a root",
        ),
        (
            mounts(vec![memory_mount("/r"), memory_mount("/data")], None),
            "mounts[1]: '/data' is already granted by grants[0]",
        ),
    ] {
        assert_eq!(run_both(&wv, opts), [invalid(words), invalid(words)]);
    }
    // A root's path is a folder of the host's, as a grant's is, and is refused as one.
    let rootless = invalid_grant("root: the path is empty");
    let opts = mounts(vec![], Some(Root::Folder(PathBuf::new())));
    assert_eq!(run_both(&wv, opts), [rootless.clone(), rootless]);
}

#[test]
fn nested_grants_a_mount_beside_a_grant_and_a_whole_mount_are_still_accepted() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let host = TempDir::new().unwrap();
    let inner = TempDir::new().unwrap();
    let opts = RunOptions {
        grants: vec![
            Grant::read_only(host.path(), "/data"),
            Grant::read_only(inner.path(), "/data/inner"),
            Grant::read_only(store.path(), "/store"),
        ],
        mounts: vec![memory_mount("/reports")],
        cwd: Some("/data/inner".to_string()),
        ..RunOptions::default()
    };
    assert_eq!(wv.run("plain", &[], opts).unwrap().exit_code, Some(0));
    let whole = RunOptions {
        mounts: vec![memory_mount("/")],
        ..RunOptions::default()
    };
    assert_eq!(wv.run("plain", &[], whole).unwrap().exit_code, Some(0));
}

#[test]
fn an_env_key_or_value_or_an_argument_the_guest_cannot_read_is_refused() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let env = |key: &str, value: &str| RunOptions {
        env: BTreeMap::from([(key.to_string(), value.to_string())]),
        ..RunOptions::default()
    };
    for (opts, words) in [
        (env("A=B", "1"), "invalid env key 'A=B'"),
        (env("", "1"), "invalid env key ''"),
        (
            env("_PYTHON_SYSCONFIGDATA_NAME", "x"),
            "env key '_PYTHON_SYSCONFIGDATA_NAME' is reserved: a name that begins with \
             _PYTHON_ steers CPython's start",
        ),
        (
            env("A\0B", "1"),
            "env: a key must not contain a NUL character",
        ),
        (
            env("A", "1\0two"),
            "env['A'] must not contain a NUL character",
        ),
    ] {
        assert_eq!(run_both(&wv, opts), [invalid(words), invalid(words)]);
    }
    assert_eq!(
        refused(wv.run("plain", &["ok", "a\0b"], RunOptions::default())),
        invalid("args[1] must not contain a NUL character")
    );
    assert_eq!(
        refused(wv.run_wasm(b"not a module", &["mine\0"], RunOptions::default())),
        invalid("args[0] must not contain a NUL character")
    );
}

#[test]
fn a_limit_that_cannot_hold_is_refused_for_a_run_a_session_and_a_turn() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let positive = |name: &str| invalid(&format!("{name} must be positive, or None for no limit"));
    let past = invalid("max_memory_bytes cannot exceed 4 GiB (4294967296)");
    for (opts, expected) in [
        (
            RunOptions {
                max_memory_bytes: Some(0),
                ..RunOptions::default()
            },
            positive("max_memory_bytes"),
        ),
        (
            RunOptions {
                max_memory_bytes: Some((4 << 30) + 1),
                ..RunOptions::default()
            },
            past.clone(),
        ),
        (
            RunOptions {
                max_open_files: Some(0),
                ..RunOptions::default()
            },
            positive("max_open_files"),
        ),
        (
            RunOptions {
                timeout: Some(Duration::ZERO),
                ..RunOptions::default()
            },
            positive("timeout"),
        ),
    ] {
        assert_eq!(run_both(&wv, opts), [expected.clone(), expected]);
    }
    for (opts, expected) in [
        (
            SessionOptions {
                max_memory_bytes: Some(0),
                ..SessionOptions::default()
            },
            positive("max_memory_bytes"),
        ),
        (
            SessionOptions {
                max_memory_bytes: Some((4 << 30) + 1),
                ..SessionOptions::default()
            },
            past,
        ),
        (
            SessionOptions {
                max_open_files: Some(0),
                ..SessionOptions::default()
            },
            positive("max_open_files"),
        ),
        (
            SessionOptions {
                timeout: Some(Some(Duration::ZERO)),
                ..SessionOptions::default()
            },
            positive("timeout"),
        ),
        (
            SessionOptions {
                lifetime: Some(Duration::ZERO),
                ..SessionOptions::default()
            },
            positive("lifetime"),
        ),
    ] {
        // `quiet` has sessions and no file in the store, so a refusal made after the store is
        // read would be "not installed".
        assert_eq!(refused(wv.open_session("quiet", opts)), expected);
    }
    let lifted = SessionOptions {
        max_memory_bytes: Some(4 << 30),
        timeout: Some(None),
        lifetime: None,
        max_open_files: None,
        shutdown_timeout: Duration::ZERO,
        ..SessionOptions::default()
    };
    let s = wv.open_session("toy", lifted).unwrap();
    assert_eq!(
        refused(s.run("one;", TurnOptions::default().timeout(Duration::ZERO))),
        positive("timeout")
    );
    let done = s.run("one;", TurnOptions::default().no_timeout()).unwrap();
    assert_eq!(done.stdout, b"one;");
}

#[test]
fn code_for_a_snapshot_past_sixteen_mib_is_refused() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let code = "x".repeat((16 << 20) + 1);
    assert_eq!(
        refused(wv.make_snapshot("toy", code.as_str(), SessionOptions::default())),
        invalid("code must be at most 16,777,216 bytes as UTF-8")
    );
    assert_eq!(
        refused(wv.make_snapshot("nope", code.as_str(), SessionOptions::default())).0,
        "UNKNOWN_PROGRAM",
        "the name comes first"
    );
}

/// A working directory, and Python's library folder, are refused from a store that holds no
/// file of Python, where a later step would have said it is not installed.
#[test]
fn a_working_directory_and_pythons_library_folder_are_refused_before_the_store_is_read() {
    let store = TempDir::new().unwrap();
    let wv = empty_door(store.path());
    let host = TempDir::new().unwrap();
    let data = || vec![Grant::read_only(host.path(), "/data")];
    let unserved = r#"cwd "/elsewhere": no root, grant or mount of this call serves it"#;
    let pwd = "env must not set PWD; name the working directory with cwd";
    let run = |opts: RunOptions| refused(wv.run("python", &[], opts));
    let cwd = |dir: &str| RunOptions {
        grants: data(),
        cwd: Some(dir.to_string()),
        ..RunOptions::default()
    };
    assert_eq!(run(cwd("/elsewhere")), invalid_grant(unserved));
    // An import path entry that only the call's root serves is served by a writable place.
    let import = |root: Option<Root>| RunOptions {
        import_path: vec!["/lib".to_string()],
        root,
        ..RunOptions::default()
    };
    assert_eq!(
        run(import(Some(Root::Private))),
        invalid(
            "import_path[0] '/lib' is served by root, which is writable; only a read-only \
             grant may serve it"
        )
    );
    assert_eq!(
        run(import(None)),
        invalid("import_path[0] '/lib': no grant serves it")
    );
    assert_eq!(
        run(cwd("work")),
        invalid_grant(r#"cwd must be an absolute sandbox path; got "work""#)
    );
    let with_pwd = RunOptions {
        env: BTreeMap::from([("PWD".to_string(), "/data".to_string())]),
        ..RunOptions::default()
    };
    assert_eq!(run(with_pwd), invalid_grant(pwd));
    let session = SessionOptions {
        grants: data(),
        cwd: Some("/elsewhere".to_string()),
        ..SessionOptions::default()
    };
    assert_eq!(
        refused(wv.open_session("python", session)),
        invalid_grant(unserved)
    );
    let snapshot = SessionOptions {
        env: BTreeMap::from([("PWD".to_string(), "/data".to_string())]),
        ..SessionOptions::default()
    };
    assert_eq!(
        refused(wv.make_snapshot("python", "pass", snapshot)),
        invalid_grant(pwd)
    );

    let reserved = |path: &str| {
        invalid_grant(&format!(
            "mounting the library of 'python' failed: sandbox path '{path}' is reserved for \
             Python's library (/usr/local/lib)"
        ))
    };
    let at = |path: &str| RunOptions {
        grants: vec![Grant::read_only(host.path(), path)],
        ..RunOptions::default()
    };
    assert_eq!(run(at("/usr/local/lib/x")), reserved("/usr/local/lib/x"));
    let mounted = RunOptions {
        mounts: vec![memory_mount("/usr/local/lib")],
        ..RunOptions::default()
    };
    assert_eq!(run(mounted), reserved("/usr/local/lib"));
    let rooted = RunOptions {
        root: Some(Root::Private),
        cwd: Some("/usr/local/lib".to_string()),
        ..RunOptions::default()
    };
    assert_eq!(run(rooted), reserved("/usr/local/lib"));
    let session = SessionOptions {
        grants: vec![Grant::read_only(host.path(), "/usr/local/lib")],
        ..SessionOptions::default()
    };
    assert_eq!(
        refused(wv.open_session("python3", session)),
        reserved("/usr/local/lib")
    );
    // A grant's sandbox path is checked from the same empty store.
    assert_eq!(
        run(at("/a/../b")),
        invalid("grants[0]: invalid path '/a/../b'")
    );
}

#[test]
fn pythons_library_folder_is_pythons_alone() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let host = TempDir::new().unwrap();
    let opts = RunOptions {
        grants: vec![Grant::read_only(host.path(), "/usr/local/lib")],
        cwd: Some("/usr/local/lib".to_string()),
        ..RunOptions::default()
    };
    assert_eq!(
        wv.run("plain", &[], opts.clone()).unwrap().exit_code,
        Some(0)
    );
    assert_eq!(
        wv.run_wasm(&command(), &["mine"], opts).unwrap().exit_code,
        Some(0)
    );
}

/// A toy snapshot, for a start of another program from it.
fn toy_image(wv: &Wasiverse) -> Snapshot {
    let toy = wv.open_session("toy", SessionOptions::default()).unwrap();
    toy.run("one;", TurnOptions::default()).unwrap();
    toy.snapshot().unwrap()
}

/// What a program lacks is refused before a mount is lowered, from a store that holds no file of
/// the program.
#[test]
fn what_the_program_lacks_is_refused_before_its_mounts_are_read() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let image = toy_image(&wv);
    let session = SessionOptions {
        mounts: vec![missing_zip("/files")],
        ..SessionOptions::default()
    };
    assert_eq!(
        refused(wv.open_session("bare", session.clone())),
        (
            "NOT_SUPPORTED",
            "'bare' has no sessions; programs with sessions: quiet, toy".to_string()
        )
    );
    let from_image = SessionOptions {
        snapshot: Some(image.clone()),
        ..session
    };
    assert_eq!(
        refused(wv.open_session("quiet", from_image)),
        (
            "NOT_SUPPORTED",
            "'quiet' has no snapshots, so a session of it cannot start from one; \
             programs with snapshots: toy"
                .to_string()
        )
    );
    let run = RunOptions {
        mounts: vec![missing_zip("/files")],
        snapshot: Some(image),
        ..RunOptions::default()
    };
    assert_eq!(
        refused(wv.run("bare", &[], run)),
        (
            "NOT_SUPPORTED",
            "'bare' has no snapshots, so a run of it cannot start from one; \
             programs with snapshots: toy"
                .to_string()
        )
    );
}

/// The program comes first: an unknown name before a bad option, and a program without sessions
/// before a bad option of its session.
#[test]
fn the_name_and_what_the_program_lacks_come_before_the_options() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let bad_run = RunOptions {
        max_memory_bytes: Some(0),
        grants: vec![Grant::read_only("", "lib")],
        ..RunOptions::default()
    };
    assert_eq!(refused(wv.run("nope", &[], bad_run)).0, "UNKNOWN_PROGRAM");
    // An option that is a module's alone is refused for a catalog program, after its name.
    for of_a_module in [
        RunOptions {
            entrypoint: Entrypoint::Reactor,
            ..RunOptions::default()
        },
        RunOptions {
            allow_host_call: true,
            ..RunOptions::default()
        },
    ] {
        let unknown = refused(wv.run("nope", &[], of_a_module.clone()));
        assert_eq!(unknown.0, "UNKNOWN_PROGRAM");
        assert_eq!(refused(wv.run("plain", &[], of_a_module)).0, "INVALID");
    }
    let bad_session = SessionOptions {
        idle_timeout: Some(Duration::ZERO),
        max_memory_bytes: Some(0),
        ..SessionOptions::default()
    };
    assert_eq!(
        refused(wv.open_session("plain", bad_session.clone())),
        (
            "NOT_SUPPORTED",
            "'plain' has no sessions; programs with sessions: quiet, toy".to_string()
        )
    );
    assert_eq!(
        refused(wv.open_session("nope", bad_session)).0,
        "UNKNOWN_PROGRAM"
    );
}
