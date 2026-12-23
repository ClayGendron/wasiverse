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

mod common;

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::Duration;
use tempfile::TempDir;
use wasiverse::{Entrypoint, Error, Grant, Mount, MountSource, Root};
use wasiverse::{RunOptions, SessionOptions, Snapshot, TurnOptions, Wasiverse};

use common::empty_wasm;

/// Bytes that are no WebAssembly module may be any file a caller named. They are refused in words
/// that show none of them.
#[test]
fn bytes_that_are_no_module_are_refused_with_none_of_them_shown() {
    let refused = common::front_door().run_wasm(b"password", &["mine"], RunOptions::default());
    let said = refused.unwrap_err().to_string();
    assert!(said.ends_with("it is not a WebAssembly module"), "{said}");
    assert!(!said.contains("0x70") && !said.contains("pass"), "{said}");
}

fn reactor() -> Vec<u8> {
    common::node_fixture("session_program.wat")
}

fn entry(name: &str, sessions: bool, snapshots: bool, role: &str, bytes: &[u8]) -> String {
    let flags = format!("sessions = {sessions}\nsnapshots = {snapshots}\ntools = false");
    common::program_toml(name, &flags, role, bytes)
}

/// A front door over `store` with the stand-in catalog; only `toy` and `plain` are in the store.
fn door(store: &Path) -> Wasiverse {
    let (reactor, command) = (reactor(), empty_wasm());
    for (name, bytes) in [("toy", &reactor), ("plain", &command)] {
        common::install(store, name, bytes);
    }
    common::catalog_door(
        store,
        &[
            entry("toy", true, true, "reactor", &reactor),
            entry("plain", false, false, "plain", &command),
            entry("quiet", true, false, "reactor", &reactor),
            entry("bare", false, false, "plain", &command),
        ],
    )
}

/// A front door with the built-in catalog over an empty store: no program is installed.
fn empty_door(store: &Path) -> Wasiverse {
    Wasiverse::with_options(common::options(store)).unwrap()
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
    Mount::read_only(
        MountSource::Zip(PathBuf::from("/no/such/folder/files.zip")),
        at,
    )
}

fn memory_mount(at: &str) -> Mount {
    Mount::read_only(MountSource::Memory(BTreeMap::new()), at)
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
    {
        let mut o = RunOptions::default();
        o.grants = list
            .iter()
            .map(|(host, at)| Grant::read_only(*host, *at))
            .collect();
        o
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
    let mounts = |list: Vec<Mount>, root: Option<Root>| {
        let mut o = RunOptions::default();
        o.grants = vec![Grant::read_only(host.path(), "/data")];
        o.mounts = list;
        o.root = root;
        o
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
    let mut opts = RunOptions::default();
    opts.grants = vec![
        Grant::read_only(host.path(), "/data"),
        Grant::read_only(inner.path(), "/data/inner"),
        Grant::read_only(store.path(), "/store"),
    ];
    opts.mounts = vec![memory_mount("/reports")];
    opts.cwd = Some("/data/inner".to_string());
    assert_eq!(wv.run("plain", &[], opts).unwrap().exit_code, Some(0));
    let mut whole = RunOptions::default();
    whole.mounts = vec![memory_mount("/")];
    assert_eq!(wv.run("plain", &[], whole).unwrap().exit_code, Some(0));
}

/// This process remembers the store's files by their times. A program that could write one could
/// make its bytes and its times disagree, so none is given the store to write.
#[test]
fn a_writable_grant_or_a_root_over_the_store_is_refused() {
    let top = TempDir::new().unwrap();
    let store = top.path().join("programs");
    std::fs::create_dir(&store).unwrap();
    let wv = door(&store);
    let file = std::fs::read_dir(&store).unwrap().next().unwrap().unwrap();
    let over = |path: &Path| {
        let mut grant = RunOptions::default();
        grant.grants = vec![Grant::writable(path, "/out")];
        let mut root = RunOptions::default();
        root.root = Some(Root::Folder(path.to_path_buf()));
        let mut session = SessionOptions::default();
        session.grants = vec![Grant::writable(path, "/out")];
        [
            refused(wv.run("plain", &[], grant)),
            refused(wv.run("plain", &[], root)),
            refused(wv.open_session("toy", session)),
        ]
    };
    for path in [top.path(), &store, &file.path()] {
        for (code, words) in over(path) {
            assert_eq!(code, "INVALID_GRANT", "{words}");
            assert!(words.contains("overlaps the store"), "{words}");
        }
    }
    // A folder beside the store is the caller's to give.
    let beside = TempDir::new().unwrap();
    for (code, words) in over(beside.path()) {
        assert_eq!(code, "accepted", "{words}");
    }
}

#[test]
fn an_env_key_or_value_or_an_argument_the_guest_cannot_read_is_refused() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let env = |key: &str, value: &str| {
        let mut o = RunOptions::default();
        o.env = BTreeMap::from([(key.to_string(), value.to_string())]);
        o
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
            {
                let mut o = RunOptions::default();
                o.max_memory_bytes = Some(0);
                o
            },
            positive("max_memory_bytes"),
        ),
        (
            {
                let mut o = RunOptions::default();
                o.max_memory_bytes = Some((4 << 30) + 1);
                o
            },
            past.clone(),
        ),
        (
            {
                let mut o = RunOptions::default();
                o.max_open_files = Some(0);
                o
            },
            positive("max_open_files"),
        ),
        (
            {
                let mut o = RunOptions::default();
                o.timeout = Some(Duration::ZERO);
                o
            },
            positive("timeout"),
        ),
    ] {
        assert_eq!(run_both(&wv, opts), [expected.clone(), expected]);
    }
    for (opts, expected) in [
        (
            {
                let mut o = SessionOptions::default();
                o.max_memory_bytes = Some(0);
                o
            },
            positive("max_memory_bytes"),
        ),
        (
            {
                let mut o = SessionOptions::default();
                o.max_memory_bytes = Some((4 << 30) + 1);
                o
            },
            past,
        ),
        (
            {
                let mut o = SessionOptions::default();
                o.max_open_files = Some(0);
                o
            },
            positive("max_open_files"),
        ),
        (
            {
                let mut o = SessionOptions::default();
                o.timeout = Some(Duration::ZERO);
                o
            },
            positive("timeout"),
        ),
        (
            {
                let mut o = SessionOptions::default();
                o.lifetime = Some(Duration::ZERO);
                o
            },
            positive("lifetime"),
        ),
    ] {
        // `quiet` has sessions and no file in the store, so a refusal made after the store is
        // read would be "not installed".
        assert_eq!(refused(wv.open_session("quiet", opts)), expected);
    }
    let mut lifted = SessionOptions::default();
    lifted.max_memory_bytes = Some(4 << 30);
    lifted.timeout = None;
    lifted.lifetime = None;
    lifted.max_open_files = None;
    lifted.shutdown_timeout = Duration::ZERO;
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
    let cwd = |dir: &str| {
        let mut o = RunOptions::default();
        o.grants = data();
        o.cwd = Some(dir.to_string());
        o
    };
    assert_eq!(run(cwd("/elsewhere")), invalid_grant(unserved));
    // An import path entry that only the call's root serves is served by a writable place.
    let import = |root: Option<Root>| {
        let mut o = RunOptions::default();
        o.import_path = vec!["/lib".to_string()];
        o.root = root;
        o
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
    let mut with_pwd = RunOptions::default();
    with_pwd.env = BTreeMap::from([("PWD".to_string(), "/data".to_string())]);
    assert_eq!(run(with_pwd), invalid_grant(pwd));
    let mut session = SessionOptions::default();
    session.grants = data();
    session.cwd = Some("/elsewhere".to_string());
    assert_eq!(
        refused(wv.open_session("python", session)),
        invalid_grant(unserved)
    );
    let mut snapshot = SessionOptions::default();
    snapshot.env = BTreeMap::from([("PWD".to_string(), "/data".to_string())]);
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
    let at = |path: &str| {
        let mut o = RunOptions::default();
        o.grants = vec![Grant::read_only(host.path(), path)];
        o
    };
    assert_eq!(run(at("/usr/local/lib/x")), reserved("/usr/local/lib/x"));
    let mut mounted = RunOptions::default();
    mounted.mounts = vec![memory_mount("/usr/local/lib")];
    assert_eq!(run(mounted), reserved("/usr/local/lib"));
    let mut rooted = RunOptions::default();
    rooted.root = Some(Root::Private);
    rooted.cwd = Some("/usr/local/lib".to_string());
    assert_eq!(run(rooted), reserved("/usr/local/lib"));
    let mut session = SessionOptions::default();
    session.grants = vec![Grant::read_only(host.path(), "/usr/local/lib")];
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
    let mut opts = RunOptions::default();
    opts.grants = vec![Grant::read_only(host.path(), "/usr/local/lib")];
    opts.cwd = Some("/usr/local/lib".to_string());
    assert_eq!(
        wv.run("plain", &[], opts.clone()).unwrap().exit_code,
        Some(0)
    );
    assert_eq!(
        wv.run_wasm(&empty_wasm(), &["mine"], opts)
            .unwrap()
            .exit_code,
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
    let mut session = SessionOptions::default();
    session.mounts = vec![missing_zip("/files")];
    assert_eq!(
        refused(wv.open_session("bare", session.clone())),
        (
            "NOT_SUPPORTED",
            "'bare' has no sessions; programs with sessions: quiet, toy".to_string()
        )
    );
    let mut from_image = session;
    from_image.snapshot = Some(image.clone());
    assert_eq!(
        refused(wv.open_session("quiet", from_image)),
        (
            "NOT_SUPPORTED",
            "'quiet' has no snapshots, so a session of it cannot start from one; \
             programs with snapshots: toy"
                .to_string()
        )
    );
    let mut run = RunOptions::default();
    run.mounts = vec![missing_zip("/files")];
    run.snapshot = Some(image);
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

/// JavaScript's and Perl's programs start a session from a snapshot, and no run of either can. The
/// store holds neither, and the mount could not be read, so the refusal comes before both.
#[test]
fn a_js_or_perl_run_from_a_snapshot_is_refused_before_any_work() {
    let store = TempDir::new().unwrap();
    let image = toy_image(&door(store.path()));
    let empty = TempDir::new().unwrap();
    let wv = empty_door(empty.path());
    let mut opts = RunOptions::default();
    opts.mounts = vec![missing_zip("/files")];
    opts.snapshot = Some(image);
    for name in ["js", "node", "perl"] {
        let words = format!(
            "a run of '{name}' cannot start from a snapshot; open a session from it instead"
        );
        assert_eq!(refused(wv.run(name, &[], opts.clone())), invalid(&words));
    }
    // Python's run can, so its call goes on to the mount and is refused there.
    let python = refused(wv.run("python", &[], opts)).1;
    assert!(python.starts_with("mounts[0]: "), "{python}");
}

/// What a run of the two cannot do, a session and another snapshot still can. The rule goes by
/// the name, so it holds for a program a caller's own catalog gives it.
#[test]
fn a_js_or_perl_snapshot_starts_a_session_and_another_snapshot() {
    let store = TempDir::new().unwrap();
    let program = reactor();
    let mut entries = Vec::new();
    for name in ["js", "perl"] {
        common::install(store.path(), name, &program);
        entries.push(entry(name, true, true, "reactor", &program));
    }
    let wv = common::catalog_door(store.path(), &entries);
    for name in ["js", "perl"] {
        let from = |image: Snapshot| {
            let mut o = SessionOptions::default();
            o.snapshot = Some(image);
            o
        };
        let first = wv
            .make_snapshot(name, "one;", SessionOptions::default())
            .unwrap();
        let second = wv.make_snapshot(name, "two;", from(first)).unwrap();
        let session = wv.open_session(name, from(second.clone())).unwrap();
        let turn = session.run("three;", TurnOptions::default()).unwrap();
        assert_eq!(turn.stdout, b"one;two;three;");
        let mut run = RunOptions::default();
        run.snapshot = Some(second);
        assert_eq!(refused(wv.run(name, &[], run)).0, "INVALID");
    }
}

/// The program comes first: an unknown name before a bad option, and a program without sessions
/// before a bad option of its session.
#[test]
fn the_name_and_what_the_program_lacks_come_before_the_options() {
    let store = TempDir::new().unwrap();
    let wv = door(store.path());
    let mut bad_run = RunOptions::default();
    bad_run.max_memory_bytes = Some(0);
    bad_run.grants = vec![Grant::read_only("", "lib")];
    assert_eq!(refused(wv.run("nope", &[], bad_run)).0, "UNKNOWN_PROGRAM");
    // An option that is a module's alone is refused for a catalog program, after its name.
    for of_a_module in [
        {
            let mut o = RunOptions::default();
            o.entrypoint = Entrypoint::Reactor;
            o
        },
        {
            let mut o = RunOptions::default();
            o.allow_host_call = true;
            o
        },
    ] {
        let unknown = refused(wv.run("nope", &[], of_a_module.clone()));
        assert_eq!(unknown.0, "UNKNOWN_PROGRAM");
        assert_eq!(refused(wv.run("plain", &[], of_a_module)).0, "INVALID");
    }
    let mut bad_session = SessionOptions::default();
    bad_session.idle_timeout = Some(Duration::ZERO);
    bad_session.max_memory_bytes = Some(0);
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
