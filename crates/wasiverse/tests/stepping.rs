#![forbid(unsafe_code)]
//! The front door's loop and options on modules written for these checks: a run stepped by hand on
//! one thread and answered on another, the same run answered from callbacks, output streamed as
//! written, memory, zip and provider mounts, a private or a given root, determinism, a cancelled
//! run, and Python's own options refused before anything starts. A session's turns, stepped by
//! hand and cancelled, are checked beside the other session checks.

mod common;

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use wasiverse::StopReason;
use wasiverse::{
    Answer, CancelHandle, Determinism, Errno, Event, FsError, FsReply, FsRequest, Grant,
    HandleFileProvider, Mount, MountSource, Next, OnHostCall, OnOutput, OutputChunk, OutputStream,
    RefusedAt, RefusedCause, Root, Run, RunOptions, Wasiverse,
};
use wasiverse::{Cache, WasiverseOptions};

use common::{fixture, front_door};

fn pong() -> OnHostCall {
    OnHostCall::new(|request| {
        let mut reply = b"pong:".to_vec();
        reply.extend_from_slice(request);
        Some(reply)
    })
}

#[test]
fn a_run_steps_on_a_worker_thread_and_is_answered_on_another() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.on_host_call = Some(pong());
    let mut run: Run = wv
        .start_wasm(&fixture("host_door.wat"), &["door"], opts)
        .unwrap();
    let mut events = Vec::new();
    let done = loop {
        let worker = std::thread::spawn(move || {
            let next = run.step();
            (run, next)
        });
        let (back, next) = worker.join().unwrap();
        run = back;
        match next.unwrap() {
            Next::Done(done) => break done,
            Next::Event(Event::HostCall { request, .. }) => {
                events.push(request.clone());
                let mut reply = b"pong:".to_vec();
                reply.extend_from_slice(&request);
                run.answer(Answer::HostCall(Some(reply))).unwrap();
            }
            Next::Event(other) => panic!("unexpected event {other:?}"),
        }
    };
    assert_eq!(events, vec![b"ping".to_vec()]);
    assert_eq!(done.exit_code, Some(0));
    assert_eq!(done.stdout, b"pong:ping");
}

#[test]
fn a_step_before_the_last_event_is_answered_is_refused() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.on_host_call = Some(pong());
    let mut run = wv
        .start_wasm(&fixture("host_door.wat"), &["door"], opts)
        .unwrap();
    assert!(matches!(
        run.step().unwrap(),
        Next::Event(Event::HostCall { .. })
    ));
    let refused = run.step().unwrap_err();
    assert_eq!(refused.code(), "INVALID_STATE", "{refused:?}");
    assert_eq!(
        refused.to_string(),
        "answer the last event before the next step"
    );
    let wrong = run
        .answer(Answer::File(Err(FsError::errno(Errno::NoSys))))
        .unwrap_err();
    assert!(
        matches!(wrong, wasiverse::Error::InvalidState { .. }),
        "{wrong:?}"
    );
    assert_eq!(wrong.to_string(), "the answer is not of the event's kind");
}

#[test]
fn a_caller_that_answers_a_host_call_out_of_time_stops_the_run_timeout() {
    // A caller that waits for its own code stops a little before the run's time does. The program
    // here writes and exits 0 when it is told there is no host, so it must not be told so.
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.on_host_call = Some(pong());
    opts.timeout = Some(std::time::Duration::from_secs(3600));
    let mut run = wv
        .start_wasm(&fixture("host_door.wat"), &["door"], opts)
        .unwrap();
    assert!(matches!(
        run.step().unwrap(),
        Next::Event(Event::HostCall { .. })
    ));
    run.answer(Answer::Timeout).unwrap();
    let Next::Done(done) = run.step().unwrap() else {
        panic!("the run went on");
    };
    assert_eq!(done.stopped, Some(StopReason::Timeout));
    assert_eq!((done.exit_code, done.stdout), (None, Vec::new()));
}

#[test]
fn a_blocking_run_answers_from_its_callbacks_and_a_missing_host_faults() {
    let wv = front_door();
    let wasm = fixture("host_door.wat");
    let mut opts = RunOptions::default();
    opts.on_host_call = Some(pong());
    assert_eq!(
        wv.run_wasm(&wasm, &["door"], opts).unwrap().stdout,
        b"pong:ping"
    );
    let mut refusing = RunOptions::default();
    refusing.on_host_call = Some(OnHostCall::new(|_| None));
    assert_eq!(
        wv.run_wasm(&wasm, &["door"], refusing).unwrap().stdout,
        b"HOST_FAULT"
    );
}

#[test]
fn output_streams_as_written_and_is_cut_at_the_limit() {
    let wv = front_door();
    let seen: Arc<Mutex<Vec<OutputChunk>>> = Arc::default();
    let sink = Arc::clone(&seen);
    let mut opts = RunOptions::default();
    opts.max_output_bytes = Some(8);
    opts.on_output = Some(OnOutput::new(move |c| sink.lock().unwrap().push(c.clone())));
    let done = wv
        .run_wasm(&fixture("output_burst.wat"), &["out"], opts)
        .unwrap();
    assert_eq!(done.stdout, b"01234567");
    assert_eq!(done.truncated, vec![OutputStream::Stdout]);
    let chunks = seen.lock().unwrap().clone();
    let shown: Vec<_> = chunks
        .iter()
        .map(|c| (c.stream, c.data.clone(), c.truncated))
        .collect();
    assert_eq!(
        shown,
        vec![(OutputStream::Stdout, b"01234567".to_vec(), true)]
    );
}

#[test]
fn a_stepped_run_hands_out_output_that_needs_no_answer() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.on_output = Some(OnOutput::new(|_| {}));
    opts.output_keep = wasiverse::OutputKeep::Tail;
    let mut run = wv
        .start_wasm(&fixture("output_burst.wat"), &["out"], opts)
        .unwrap();
    let Next::Event(Event::Output(chunk)) = run.step().unwrap() else {
        panic!("expected output");
    };
    assert_eq!(chunk.data, b"0123456789ABCDEF");
    let Next::Done(done) = run.step().unwrap() else {
        panic!("expected the end");
    };
    assert_eq!(done.exit_code, Some(0));
    assert!(run.step().is_err());
}

/// One file the program may read, served by the caller.
struct OneFile;

impl HandleFileProvider for OneFile {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        match request {
            FsRequest::StatPath { .. } | FsRequest::Open { .. } => {
                Err(FsError::errno(Errno::Acces))
            }
            _ => Err(FsError::errno(Errno::NoSys)),
        }
    }
}

#[test]
fn a_mount_the_caller_serves_is_handed_out_as_file_events() {
    let wv = front_door();
    let mut files = BTreeMap::new();
    files.insert("hello.txt".to_string(), b"data-from-mount".to_vec());
    let mut opts = RunOptions::default();
    opts.mounts = vec![Mount::read_only(MountSource::Memory(files), "/")];
    let memory = wv
        .run_wasm(&fixture("fs_roundtrip.wat"), &["fs"], opts)
        .unwrap();
    assert!(memory.stdout.starts_with(b"data-from-mount"));

    let mut served = RunOptions::default();
    served.mounts = vec![Mount::writable(
        MountSource::Provider(Arc::new(OneFile)),
        "/work",
    )];
    let mut run = wv
        .start_wasm(&fixture("mount_write.wat"), &["mw_ok"], served)
        .unwrap();
    let mut mounts_seen = Vec::new();
    loop {
        match run.step().unwrap() {
            Next::Done(_) => break,
            Next::Event(Event::File { mount, .. }) => {
                mounts_seen.push(mount);
                run.answer(Answer::File(Err(FsError::errno(Errno::Acces))))
                    .unwrap();
            }
            Next::Event(other) => panic!("unexpected event {other:?}"),
        }
    }
    assert!(!mounts_seen.is_empty());
    assert!(mounts_seen.iter().all(|m| m == "/work"));
}

/// A mount that logs each path it is asked to stat, and finds none.
#[derive(Default)]
struct StatLog(Mutex<Vec<String>>);

impl HandleFileProvider for StatLog {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        if let FsRequest::StatPath { path, .. } = request {
            self.0.lock().unwrap().push(path);
        }
        Err(FsError::errno(Errno::NoEnt))
    }
}

#[test]
fn a_provider_is_given_no_path_with_a_colon_a_backslash_or_a_nul() {
    let wv = front_door();
    // The program stats `ok` on the mount, then the name, and exits with the name's errno.
    for (name, spelled) in [("a:b", "a:b"), ("a\\b", "a\\5cb"), ("a\0b", "a\\00b")] {
        let program = wat::parse_str(format!(
            r#"(module
              (import "wasi_snapshot_preview1" "path_filestat_get"
                (func $stat (param i32 i32 i32 i32 i32) (result i32)))
              (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
              (memory (export "memory") 1)
              (data (i32.const 16) "{spelled}")
              (data (i32.const 32) "ok")
              (func (export "_start")
                (drop (call $stat (i32.const 3) (i32.const 0) (i32.const 32) (i32.const 2) (i32.const 64)))
                (call $exit
                  (call $stat (i32.const 3) (i32.const 0) (i32.const 16) (i32.const 3) (i32.const 64)))))"#
        ))
        .unwrap();
        let log = Arc::new(StatLog::default());
        let mut opts = RunOptions::default();
        opts.mounts = vec![Mount::read_only(
            MountSource::Provider(log.clone()),
            "/work",
        )];
        let done = wv.run_wasm(&program, &["stat"], opts).unwrap();
        // EINVAL is 28, where the provider's ENOENT would be 44.
        assert_eq!((name, done.exit_code), (name, Some(28)), "{done:?}");
        assert_eq!(*log.0.lock().unwrap(), ["ok"], "{name}");
    }
}

/// A mount that logs the target of each link it is asked to make, and makes none.
#[derive(Default)]
struct LinkLog(Mutex<Vec<String>>);

impl HandleFileProvider for LinkLog {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        if let FsRequest::Symlink { target, .. } = request {
            self.0.lock().unwrap().push(target);
        }
        Err(FsError::errno(Errno::NoSys))
    }
}

#[test]
fn a_provider_is_given_no_link_target_with_a_colon_a_backslash_or_a_nul() {
    let wv = front_door();
    // The program links `l` to `ok` on the mount, then `m` to the target, and exits with the
    // second link's errno. A provider that makes real links may join a target onto a folder.
    for (name, spelled) in [("C:x", "C:x"), ("a\\b", "a\\5cb"), ("a\0b", "a\\00b")] {
        let program = wat::parse_str(format!(
            r#"(module
              (import "wasi_snapshot_preview1" "path_symlink"
                (func $symlink (param i32 i32 i32 i32 i32) (result i32)))
              (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
              (memory (export "memory") 1)
              (data (i32.const 16) "{spelled}")
              (data (i32.const 32) "ok")
              (data (i32.const 48) "l")
              (data (i32.const 56) "m")
              (func (export "_start")
                (drop (call $symlink (i32.const 32) (i32.const 2) (i32.const 3) (i32.const 48) (i32.const 1)))
                (call $exit
                  (call $symlink (i32.const 16) (i32.const 3) (i32.const 3) (i32.const 56) (i32.const 1)))))"#
        ))
        .unwrap();
        let log = Arc::new(LinkLog::default());
        let mut opts = RunOptions::default();
        opts.mounts = vec![Mount::writable(MountSource::Provider(log.clone()), "/work")];
        let done = wv.run_wasm(&program, &["link"], opts).unwrap();
        // EINVAL is 28, where the provider's ENOSYS would be 52.
        assert_eq!((name, done.exit_code), (name, Some(28)), "{done:?}");
        assert_eq!(*log.0.lock().unwrap(), ["ok"], "{name}");
    }
}

/// A mount whose every stat and open gives a file of 2^63 bytes, a size no program can read.
struct HugeFile;

impl HandleFileProvider for HugeFile {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let stat = wasiverse::FileStat::regular(7, 1 << 63, 0);
        match request {
            FsRequest::StatPath { .. } | FsRequest::StatHandle { .. } => Ok(FsReply::Stat(stat)),
            FsRequest::Open { .. } => Ok(FsReply::Opened(wasiverse::OpenedHandle::new(1, stat))),
            _ => Ok(FsReply::Unit),
        }
    }
}

#[test]
fn a_stat_of_2_63_bytes_or_more_is_the_mounts_fault() {
    let wv = front_door();
    // The program stats `a` by path, then opens it, and exits with the sum of the two errnos.
    // Each call must fail with EIO, which is 29, so the sum is 58.
    let program = wat::parse_str(
        r#"(module
          (import "wasi_snapshot_preview1" "path_filestat_get"
            (func $stat (param i32 i32 i32 i32 i32) (result i32)))
          (import "wasi_snapshot_preview1" "path_open"
            (func $open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
          (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
          (memory (export "memory") 1)
          (data (i32.const 16) "a")
          (func (export "_start")
            (call $exit
              (i32.add
                (call $stat (i32.const 3) (i32.const 0) (i32.const 16) (i32.const 1) (i32.const 64))
                (call $open (i32.const 3) (i32.const 0) (i32.const 16) (i32.const 1) (i32.const 0)
                  (i64.const 2) (i64.const 0) (i32.const 0) (i32.const 32))))))"#,
    )
    .unwrap();
    let mut opts = RunOptions::default();
    opts.mounts = vec![Mount::read_only(
        MountSource::Provider(Arc::new(HugeFile)),
        "/work",
    )];
    let done = wv.run_wasm(&program, &["stat"], opts).unwrap();
    assert_eq!(done.exit_code, Some(58), "{done:?}");
    assert!(
        done.files.faults.iter().all(|f| f.error.contains("2^63")) && done.files.faults.len() == 2,
        "{:?}",
        done.files.faults
    );
}

#[test]
fn a_cancelled_handle_stops_a_run_that_starts_after() {
    let wv = front_door();
    let cancel = CancelHandle::new();
    cancel.cancel();
    let mut opts = RunOptions::default();
    opts.cancel = Some(cancel);
    opts.max_fuel = None;
    let done = wv
        .run_wasm(&fixture("spin_infinite.wat"), &["spin"], opts)
        .unwrap();
    assert_eq!(done.stopped, Some(StopReason::Cancelled));
    assert_eq!(done.fuel_used, None);
}

#[test]
fn a_run_handle_cancels_from_another_thread() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.max_fuel = None;
    opts.timeout = None;
    let mut run = wv
        .start_wasm(&fixture("spin_infinite.wat"), &["spin"], opts)
        .unwrap();
    let cancel = run.cancel_handle();
    let stopper = std::thread::spawn(move || cancel.cancel());
    stopper.join().unwrap();
    let Next::Done(done) = run.step().unwrap() else {
        panic!("expected the end");
    };
    assert_eq!(done.stopped, Some(StopReason::Cancelled));
}

#[test]
fn import_path_and_snapshots_are_refused_for_a_module_of_the_callers_own() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.import_path = vec!["/lib".to_string()];
    let refused = wv
        .run_wasm(&fixture("exit_code.wat"), &["exit"], opts)
        .unwrap_err();
    assert!(matches!(refused, wasiverse::Error::Invalid { .. }));
}

#[test]
fn two_mounts_the_caller_serves_at_one_path_are_refused() {
    let wv = front_door();
    let at_work = || Mount::read_only(MountSource::Provider(Arc::new(OneFile)), "/work");
    let mut opts = RunOptions::default();
    opts.mounts = vec![at_work(), at_work()];
    let refused = wv
        .run_wasm(&fixture("exit_code.wat"), &["exit"], opts)
        .unwrap_err();
    assert_eq!(
        refused.to_string(),
        "mounts[1]: '/work' is already mounted by mounts[0]"
    );
}

/// The private roots this process has made and not yet removed.
fn private_roots() -> Vec<PathBuf> {
    let prefix = format!("wasiverse-root-{}-", std::process::id());
    std::fs::read_dir(std::env::temp_dir())
        .unwrap()
        .flatten()
        .filter(|e| e.file_name().to_string_lossy().starts_with(&prefix))
        .map(|e| e.path())
        .collect()
}

#[test]
fn a_private_root_is_private_and_removed_when_the_run_ends_or_fails_to_start() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.root = Some(Root::Private);
    let run = wv
        .start_wasm(&fixture("exit_code.wat"), &["exit"], opts)
        .unwrap();
    let made = private_roots();
    assert_eq!(made.len(), 1, "{made:?}");
    // The folder holds the program's `/` and, beside it where the program cannot reach, the
    // lock that says the root is in use.
    assert!(made[0].join("root/tmp").is_dir());
    assert!(made[0].join("root/usr/local/lib").is_dir());
    assert!(made[0].join("lock").is_file());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&made[0]).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o700);
    }
    run.finish().unwrap();
    assert!(private_roots().is_empty());
    let mut failing = RunOptions::default();
    failing.root = Some(Root::Private);
    failing.grants = vec![Grant::read_only("/no/such/host/folder", "/data")];
    assert!(
        wv.run_wasm(&fixture("exit_code.wat"), &["exit"], failing)
            .is_err()
    );
    assert!(private_roots().is_empty());
}

#[test]
fn a_folder_root_is_the_programs_slash() {
    let wv = front_door();
    let folder = tempfile::TempDir::new().unwrap();
    std::fs::write(folder.path().join("hello.txt"), b"data-from-root").unwrap();
    let mut opts = RunOptions::default();
    opts.root = Some(Root::Folder(folder.path().to_path_buf()));
    let done = wv
        .run_wasm(&fixture("fs_roundtrip.wat"), &["fs"], opts)
        .unwrap();
    assert!(done.stdout.starts_with(b"data-from-root"), "{done:?}");
}

#[test]
fn a_zip_mount_serves_its_files_and_is_read_only() {
    let wv = front_door();
    let dir = tempfile::TempDir::new().unwrap();
    let path = dir.path().join("files.zip");
    let mut zip = zip::ZipWriter::new(std::fs::File::create(&path).unwrap());
    zip.start_file("hello.txt", zip::write::SimpleFileOptions::default())
        .unwrap();
    std::io::Write::write_all(&mut zip, b"data-from-zip").unwrap();
    zip.finish().unwrap();
    let mount = |writable| {
        let mut mount = Mount::read_only(MountSource::Zip(path.clone()), "/");
        mount.writable = writable;
        mount
    };
    let mut opts = RunOptions::default();
    opts.mounts = vec![mount(false)];
    let done = wv
        .run_wasm(&fixture("fs_roundtrip.wat"), &["fs"], opts)
        .unwrap();
    assert!(done.stdout.starts_with(b"data-from-zip"), "{done:?}");
    let mut writable = RunOptions::default();
    writable.mounts = vec![mount(true)];
    assert_eq!(
        wv.run_wasm(&fixture("fs_roundtrip.wat"), &["fs"], writable)
            .unwrap_err()
            .to_string(),
        "mounts[0]: a zip mount is read-only"
    );
}

#[test]
fn determinism_repeats_a_run_and_the_seed_keys_its_random_bytes() {
    let wv = front_door();
    let run = |seed: u8| {
        let mut opts = RunOptions::default();
        opts.determinism = Determinism::deterministic([seed; 32]);
        wv.run_wasm(&fixture("determinism.wat"), &["det"], opts)
            .unwrap()
            .stdout
    };
    let (a, b, c) = (run(1), run(1), run(2));
    assert_eq!(a.len(), 32);
    assert_eq!(a, b);
    assert_ne!(a[..16], c[..16]);
    assert_eq!(a[16..], c[16..]);
    let realtime = u64::from_le_bytes(a[16..24].try_into().unwrap());
    let start = Determinism::deterministic([0; 32])
        .realtime_start_ns
        .unwrap();
    assert!((start..start + 1_000_000).contains(&realtime), "{realtime}");
}

#[test]
fn pythons_own_options_are_checked_before_anything_starts() {
    let wv = front_door();
    let refused = |import_path: &[&str], grants: Vec<Grant>, local_imports: bool| {
        let mut opts = RunOptions::default();
        opts.import_path = import_path.iter().map(|s| s.to_string()).collect();
        opts.grants = grants;
        opts.local_imports = local_imports;
        wv.run("python", &[], opts).unwrap_err().to_string()
    };
    let lib = tempfile::TempDir::new().unwrap();
    let read_only = || vec![Grant::read_only(lib.path(), "/lib")];
    assert_eq!(
        refused(&["lib"], vec![], false),
        "import_path[0]: must be absolute, got 'lib'"
    );
    assert_eq!(
        refused(&["/lib"], vec![], false),
        "import_path[0] '/lib': no grant serves it"
    );
    assert_eq!(
        refused(&["/lib"], vec![Grant::writable(lib.path(), "/lib")], false),
        "import_path[0] '/lib' is served by grants[0], which is writable; \
         only a read-only grant may serve it"
    );
    let whole = |writable| {
        let mut mount = Mount::read_only(MountSource::Memory(BTreeMap::new()), "/");
        mount.writable = writable;
        mount
    };
    let mut under_a_mount = RunOptions::default();
    under_a_mount.import_path = vec!["/lib".to_string()];
    under_a_mount.grants = read_only();
    under_a_mount.mounts = vec![whole(false)];
    let served = wv
        .run("python", &[], under_a_mount)
        .unwrap_err()
        .to_string();
    assert!(
        !served.contains("import_path"),
        "a read-only grant closer than a mount serves the entry: {served}"
    );
    let mut by_the_mount = RunOptions::default();
    by_the_mount.import_path = vec!["/lib/x".to_string()];
    by_the_mount.mounts = vec![whole(false), {
        let mut o = whole(false);
        o.sandbox_path = "/lib".to_string();
        o
    }];
    by_the_mount.grants = vec![Grant::read_only(lib.path(), "/")];
    assert_eq!(
        wv.run("python", &[], by_the_mount).unwrap_err().to_string(),
        "import_path[0] '/lib/x' is served by mounts[1]; only a read-only grant may serve it"
    );
    assert_eq!(
        refused(&["/lib/a\nb"], read_only(), false),
        "import_path[0]: a control character cannot be on the import path"
    );
    assert_eq!(
        refused(&["/lib/../etc"], read_only(), false),
        "import_path[0]: invalid path '/lib/../etc'"
    );
    assert!(
        refused(&[], vec![], true).contains("local_imports"),
        "local imports need a Python set that names them"
    );
    let mut local = RunOptions::default();
    local.local_imports = true;
    assert!(
        matches!(
            wv.run("python", &[], local),
            Err(wasiverse::Error::Store(_))
        ),
        "a Python in the store that cannot take local imports is the store's shortfall"
    );
    let mut jq = RunOptions::default();
    jq.import_path = vec!["/lib".to_string()];
    assert_eq!(
        wv.run("jq", &[], jq).unwrap_err().to_string(),
        "import_path= is for the Python program alone, not 'jq'"
    );
}

#[test]
fn a_run_records_its_file_calls_under_a_mount_the_caller_serves() {
    let wv = front_door();
    let mut served = RunOptions::default();
    served.mounts = vec![Mount::writable(
        MountSource::Provider(Arc::new(OneFile)),
        "/work",
    )];
    let done = wv
        .run_wasm(&fixture("mount_write.wat"), &["mw_ok"], served)
        .unwrap();
    assert_eq!(done.files.calls.get("open"), Some(&1));
    assert_eq!(done.files.refused_total, 1);
    let refused = &done.files.refused[0];
    assert_eq!(
        (
            refused.mount.as_str(),
            refused.method.as_str(),
            refused.errno
        ),
        ("/work", "open", Errno::Acces)
    );
    assert_eq!(refused.paths, ["/work/out.txt"]);
}

/// A file the caller serves, which takes each write and refuses to keep it when the handle is
/// closed with its writes, and fails on any other call.
struct RefusesAtClose(Errno);

impl HandleFileProvider for RefusesAtClose {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        match request {
            FsRequest::Open { .. } => Ok(FsReply::Opened(wasiverse::OpenedHandle::new(
                1,
                wasiverse::FileStat::regular(1, 0, 0),
            ))),
            FsRequest::StatHandle { .. } => {
                Ok(FsReply::Stat(wasiverse::FileStat::regular(1, 0, 0)))
            }
            FsRequest::Write { data, .. } => Ok(FsReply::Written(data.len() as u64)),
            FsRequest::Close { commit: true, .. } => Err(FsError::errno(self.0)),
            FsRequest::Close { .. } => Ok(FsReply::Unit),
            FsRequest::ReadAt { .. } => Err(FsError::fault(Errno::Io, "the disk is gone")),
            _ => Err(FsError::errno(Errno::NoSys)),
        }
    }
}

/// Open `out.txt` in the folder at descriptor 3 to write, write to it, read from it, and then
/// close it, or exit with it still open.
fn write_then(close: bool) -> Vec<u8> {
    write_and(if close {
        "(drop (call $fd_close (local.get $fd)))"
    } else {
        "(call $proc_exit (i32.const 0))"
    })
}

/// The same program, which ends with `end` once the file is written and read.
fn write_and(end: &str) -> Vec<u8> {
    wat::parse_str(format!(
        r#"(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_pread"
    (func $fd_pread (param i32 i32 i32 i64 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
  (memory (export "memory") 1)
  (data (i32.const 64) "out.txt")
  (data (i32.const 80) "saved")
  (func (export "_start")
    (local $fd i32)
    (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 64) (i32.const 7)
      (i32.const 9) (i64.const 66) (i64.const 0) (i32.const 0) (i32.const 24)))
    (local.set $fd (i32.load (i32.const 24)))
    (i32.store (i32.const 0) (i32.const 80))
    (i32.store (i32.const 4) (i32.const 5))
    (drop (call $fd_write (local.get $fd) (i32.const 0) (i32.const 1) (i32.const 16)))
    (i32.store (i32.const 0) (i32.const 200))
    (i32.store (i32.const 4) (i32.const 5))
    (drop (call $fd_pread (local.get $fd) (i32.const 0) (i32.const 1) (i64.const 0) (i32.const 16)))
    {end}))"#
    ))
    .unwrap()
}

/// Step `run` to the next file call it asks its caller for, or to its end.
fn next_call(run: &mut Run) -> Option<FsRequest> {
    match run.step() {
        Ok(Next::Event(Event::File { request, .. })) => Some(request),
        Ok(Next::Event(other)) => panic!("unexpected event {other:?}"),
        Ok(Next::Done(_)) | Err(_) => None,
    }
}

/// Step `run` until it asks for the open of `out.txt`, which waits for its answer then. Any call
/// before it is answered as an empty folder answers it.
fn to_the_open(run: &mut Run) {
    loop {
        match next_call(run).expect("the program opens a file") {
            FsRequest::Open { path, .. } if path == "out.txt" => return,
            _ => run
                .answer(Answer::File(Err(FsError::errno(Errno::NoEnt))))
                .unwrap(),
        }
    }
}

fn opened(handle: u64) -> Answer {
    let stat = wasiverse::FileStat::regular(1, 0, 0);
    Answer::File(Ok(FsReply::Opened(wasiverse::OpenedHandle::new(
        handle, stat,
    ))))
}

/// Each close `run` asks for from here to its end, all other calls refused.
fn closes_from_here(run: &mut Run) -> Vec<(u64, bool)> {
    let mut closes = Vec::new();
    while let Some(request) = next_call(run) {
        let answer = match request {
            FsRequest::Close { handle, commit, .. } => {
                closes.push((handle, commit));
                Ok(FsReply::Unit)
            }
            _ => Err(FsError::errno(Errno::Io)),
        };
        run.answer(Answer::File(answer)).unwrap();
    }
    closes
}

/// The mount has opened the file by the time the run is stopped, so the file is the run's to
/// close, though the program never got it.
#[test]
fn a_file_opened_as_its_run_is_stopped_is_closed_with_no_commit() {
    let wv = front_door();
    let spins = write_and("(loop $spin (br $spin))");
    for cancels in [true, false] {
        let mut opts = refusing_mount(Errno::NoSpc);
        if !cancels {
            opts.timeout = Some(std::time::Duration::from_millis(200));
        }
        let mut run = wv.start_wasm(&spins, &["w"], opts).unwrap();
        to_the_open(&mut run);
        if cancels {
            run.cancel_handle().cancel();
        } else {
            std::thread::sleep(std::time::Duration::from_millis(400));
        }
        run.answer(opened(7)).unwrap();
        assert_eq!(closes_from_here(&mut run), [(7, false)], "{cancels}");
    }
}

/// A caller that gives a run up may give up the close that follows too, before it made it. That
/// close is asked for again, however many times it is given up, and once it is answered no more.
#[test]
fn a_close_given_up_unanswered_is_asked_for_until_it_is_answered() {
    let wv = front_door();
    let opts = refusing_mount(Errno::NoSpc);
    let mut run = wv
        .start_wasm(&write_and("(loop $spin (br $spin))"), &["w"], opts)
        .unwrap();
    to_the_open(&mut run);
    run.answer(opened(7)).unwrap();
    assert!(matches!(next_call(&mut run), Some(FsRequest::Write { .. })));
    for _ in 0..3 {
        wasiverse::internal::give_up(&mut run);
        let Some(FsRequest::Close { handle, commit, .. }) = next_call(&mut run) else {
            panic!("the close is asked for");
        };
        assert_eq!((handle, commit), (7, false));
    }
    // An answer of the mount's own is an answer, though it is the one a close given up gets.
    let answer = Err(FsError::errno(Errno::Canceled));
    run.answer(Answer::File(answer)).unwrap();
    wasiverse::internal::give_up(&mut run);
    assert_eq!(closes_from_here(&mut run), []);
}

fn refusing_mount(errno: Errno) -> RunOptions {
    {
        let mut o = RunOptions::default();
        o.mounts = vec![Mount::writable(
            MountSource::Provider(Arc::new(RefusesAtClose(errno))),
            "/work",
        )];
        o
    }
}

fn refusals(
    done: &wasiverse::Completed,
) -> Vec<(String, String, Vec<String>, Errno, RefusedAt, RefusedCause)> {
    done.files
        .refused
        .iter()
        .map(|r| {
            let r = r.clone();
            (r.mount, r.method, r.paths, r.errno, r.at, r.cause)
        })
        .collect()
}

#[test]
fn the_record_names_a_write_the_folder_refused_at_close_or_at_the_end_by_its_sandbox_path() {
    let wv = front_door();
    let closed = wv
        .run_wasm(&write_then(true), &["w"], refusing_mount(Errno::NoSpc))
        .unwrap();
    let at = |at: RefusedAt, cause: RefusedCause| {
        vec![(
            "/work".to_string(),
            "close".to_string(),
            vec!["/work/out.txt".to_string()],
            Errno::NoSpc,
            at,
            cause,
        )]
    };
    assert_eq!(
        refusals(&closed),
        at(RefusedAt::Close, RefusedCause::Denied)
    );
    assert_eq!(closed.files.refused_total, 1);
    let faults: Vec<_> = closed
        .files
        .faults
        .iter()
        .map(|f| (f.method.as_str(), f.path.as_str(), f.error.as_str()))
        .collect();
    assert_eq!(faults, [("read_at", "/work/out.txt", "the disk is gone")]);

    let exited = wv
        .run_wasm(&write_then(false), &["w"], refusing_mount(Errno::NoSpc))
        .unwrap();
    assert_eq!(exited.exit_code, Some(0));
    assert_eq!(refusals(&exited), at(RefusedAt::End, RefusedCause::Denied));
}

#[test]
fn the_record_names_the_writes_a_stop_threw_away() {
    let wv = front_door();
    let mut opts = refusing_mount(Errno::NoSpc);
    opts.max_fuel = Some(2_000_000);
    let done = wv
        .run_wasm(&write_and("(loop $spin (br $spin))"), &["w"], opts)
        .unwrap();
    assert_eq!(done.exit_code, None);
    assert_eq!(
        refusals(&done),
        [(
            "/work".to_string(),
            "close".to_string(),
            vec!["/work/out.txt".to_string()],
            Errno::Canceled,
            RefusedAt::End,
            RefusedCause::Stopped,
        )]
    );
    assert_eq!(done.files.refused_total, 1);
}

#[test]
fn the_record_names_a_write_to_a_read_only_mount_as_refused_at_the_call() {
    let wv = front_door();
    let mut opts = refusing_mount(Errno::NoSpc);
    opts.mounts[0].writable = false;
    let done = wv.run_wasm(&write_then(true), &["w"], opts).unwrap();
    assert_eq!(
        refusals(&done),
        [(
            "/work".to_string(),
            "open".to_string(),
            vec!["/work/out.txt".to_string()],
            Errno::Perm,
            RefusedAt::Call,
            RefusedCause::ReadOnly,
        )]
    );
}

/// A file the caller serves, which keeps each request it is given as the JSON a Node mount reads,
/// and takes every open and write.
struct KeepsRequests(Mutex<Vec<serde_json::Value>>);

impl HandleFileProvider for KeepsRequests {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        self.0
            .lock()
            .unwrap()
            .push(serde_json::to_value(&request).unwrap());
        match request {
            FsRequest::Open { .. } => Ok(FsReply::Opened(wasiverse::OpenedHandle::new(
                1,
                wasiverse::FileStat::regular(1, 0, 0),
            ))),
            FsRequest::StatHandle { .. } => {
                Ok(FsReply::Stat(wasiverse::FileStat::regular(1, 0, 0)))
            }
            FsRequest::Write { data, .. } => Ok(FsReply::Written(data.len() as u64)),
            FsRequest::ReadAt { .. } => Ok(FsReply::Bytes(Vec::new())),
            _ => Ok(FsReply::Unit),
        }
    }
}

/// The names of the fields of each request named `kind` that `requests` holds, and of each
/// field of those fields that is itself a set of fields.
fn field_names(requests: &[serde_json::Value], kind: &str) -> Vec<Vec<String>> {
    requests
        .iter()
        .filter_map(|r| r.get(kind))
        .map(|fields| {
            let mut names = Vec::new();
            for (name, value) in fields.as_object().unwrap() {
                names.push(name.clone());
                if let Some(inner) = value.as_object() {
                    names.extend(inner.keys().map(|k| format!("{name}.{k}")));
                }
            }
            names.sort();
            names
        })
        .collect()
}

#[test]
fn a_close_says_which_file_and_whether_its_writes_are_kept_and_nothing_more() {
    let wv = front_door();
    for close in [true, false] {
        let provider = Arc::new(KeepsRequests(Mutex::new(Vec::new())));
        let mut opts = RunOptions::default();
        opts.mounts = vec![Mount::writable(
            MountSource::Provider(provider.clone()),
            "/work",
        )];
        let done = wv.run_wasm(&write_then(close), &["w"], opts).unwrap();
        assert_eq!(done.exit_code, Some(0));
        let requests = provider.0.lock().unwrap();
        // The program's own close, or the close of the file it left open at its exit.
        assert_eq!(
            field_names(&requests, "Close"),
            [["commit", "handle", "mount_id"]],
            "{requests:?}"
        );
    }
}

#[test]
fn an_open_names_a_folder_by_one_field() {
    let wv = front_door();
    let provider = Arc::new(KeepsRequests(Mutex::new(Vec::new())));
    let mut opts = RunOptions::default();
    opts.mounts = vec![Mount::writable(
        MountSource::Provider(provider.clone()),
        "/work",
    )];
    wv.run_wasm(&write_then(true), &["w"], opts).unwrap();
    let requests = provider.0.lock().unwrap();
    let opens = field_names(&requests, "Open");
    assert!(!opens.is_empty(), "{requests:?}");
    for names in opens {
        let folder: Vec<_> = names
            .iter()
            .filter(|n| n.contains("folder") || n.contains("director"))
            .collect();
        assert_eq!(folder, ["folder_only"], "{names:?}");
    }
}

#[test]
fn a_writable_grant_may_not_reach_a_folder_the_caller_protects_or_the_store() {
    let store = tempfile::TempDir::new().unwrap();
    let kept = tempfile::TempDir::new().unwrap();
    let wv = Wasiverse::with_options({
        let mut o = wasiverse::WasiverseOptions::default();
        o.store = Some(store.path().to_path_buf());
        o.cache = wasiverse::Cache::Off;
        o.protected = vec![kept.path().to_path_buf()];
        o
    })
    .unwrap();
    let program = fixture("exit_code.wat");
    for (host, named) in [
        (kept.path(), "a folder the caller protects"),
        (store.path(), "the program store"),
    ] {
        let mut opts = RunOptions::default();
        opts.grants = vec![Grant::writable(host.to_path_buf(), "/data")];
        let refused = wv.run_wasm(&program, &["echo"], opts).unwrap_err();
        assert!(
            matches!(refused, wasiverse::Error::InvalidGrant { .. }),
            "{refused:?}"
        );
        assert!(refused.to_string().contains(named), "{refused}");
        assert!(!refused.to_string().contains("artifact"), "{refused}");
    }
}

#[test]
fn no_grant_or_root_may_hold_the_folder_where_private_roots_are_made() {
    // The store is kept out of the temporary folder, so no refusal here is the store's.
    let store = tempfile::TempDir::new_in(env!("CARGO_TARGET_TMPDIR")).unwrap();
    let wv = Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.path().to_path_buf());
        o.cache = Cache::Off;
        o
    })
    .unwrap();
    let program = fixture("exit_code.wat");
    let temp = std::env::temp_dir();
    let above = temp.parent().unwrap().to_path_buf();
    let grant = |host: &std::path::Path, writable| {
        let mut o = RunOptions::default();
        let mut granted = Grant::read_only(host, "/t");
        granted.writable = writable;
        o.grants = vec![granted];
        o
    };
    let refusals = [
        grant(&temp, true),
        grant(&temp, false),
        grant(&above, true),
        {
            let mut o = RunOptions::default();
            o.root = Some(Root::Folder(temp.clone()));
            o
        },
    ];
    for opts in refusals {
        let refused = wv.run_wasm(&program, &["exit"], opts).unwrap_err();
        assert!(
            matches!(refused, wasiverse::Error::InvalidGrant { .. }),
            "{refused:?}"
        );
        assert!(
            refused
                .to_string()
                .contains("the folder where private roots are made"),
            "{refused}"
        );
    }
    // A read-only grant of a folder above it is the caller's choice to show all it holds.
    wv.run_wasm(&program, &["exit"], grant(&above, false))
        .unwrap();
    // A folder inside the temporary folder is still a grant like any other.
    let inside = tempfile::TempDir::new().unwrap();
    wv.run_wasm(&program, &["exit"], grant(inside.path(), true))
        .unwrap();
    // Another process's private root, or a folder in it, is that run's alone, even read-only.
    // It is made by hand, so the checks that count this process's roots are not disturbed.
    let other = tempfile::Builder::new()
        .prefix("wasiverse-root-elsewhere-")
        .tempdir()
        .unwrap();
    std::fs::create_dir(other.path().join("tmp")).unwrap();
    for host in [other.path().to_path_buf(), other.path().join("tmp")] {
        for writable in [false, true] {
            let refused = wv
                .run_wasm(&program, &["exit"], grant(&host, writable))
                .unwrap_err();
            assert!(
                refused
                    .to_string()
                    .contains("is or is inside a private root"),
                "{refused}"
            );
        }
    }
}

/// Exits 1 from `_start`, 2 from `_initialize` and `run` as a reactor, 3 from `third`.
const ENTRIES: &str = r#"(module
  (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
  (memory (export "memory") 1)
  (global $init (mut i32) (i32.const 0))
  (func (export "_start") (call $exit (i32.const 1)))
  (func (export "_initialize") (global.set $init (i32.const 1)))
  (func (export "run") (result i32) (i32.add (i32.const 1) (global.get $init)))
  (func (export "third") (call $exit (i32.const 3))))"#;

#[test]
fn a_module_of_the_callers_own_starts_at_the_entry_point_it_names() {
    use wasiverse::Entrypoint;
    let wv = front_door();
    let wasm = wat::parse_str(ENTRIES).unwrap();
    let exit = |entrypoint: Entrypoint| {
        let mut opts = RunOptions::default();
        opts.entrypoint = entrypoint;
        wv.run_wasm(&wasm, &["entries"], opts).map(|c| c.exit_code)
    };
    assert_eq!(exit(Entrypoint::Command).unwrap(), Some(1));
    assert_eq!(exit(Entrypoint::Reactor).unwrap(), Some(2));
    assert_eq!(exit(Entrypoint::Export("third".into())).unwrap(), Some(3));

    let missing = exit(Entrypoint::Export("no_such_export".into())).unwrap_err();
    assert!(
        matches!(missing, wasiverse::Error::Engine(_)),
        "{missing:?}"
    );
    assert!(missing.to_string().contains("no_such_export"), "{missing}");
    let empty = wv
        .run_wasm(b"not a module", &["entries"], {
            let mut o = RunOptions::default();
            o.entrypoint = Entrypoint::Export(String::new());
            o
        })
        .unwrap_err();
    assert_eq!(
        empty.to_string(),
        "entrypoint must not be empty",
        "an empty entry point is refused before the module is read"
    );
}

#[test]
fn a_catalog_program_takes_its_entry_point_from_the_catalog() {
    let wv = front_door();
    let mut opts = RunOptions::default();
    opts.entrypoint = wasiverse::Entrypoint::Reactor;
    let refused = wv.run("python", &[], opts).unwrap_err();
    assert!(
        matches!(refused, wasiverse::Error::Invalid { .. }),
        "{refused:?}"
    );
}

/// A provider that records the path of every request and finds nothing.
#[derive(Default)]
struct RecordsPaths(Mutex<Vec<String>>);

impl HandleFileProvider for RecordsPaths {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        let mut seen = self.0.lock().unwrap();
        match &request {
            FsRequest::Open { path, .. }
            | FsRequest::StatPath { path, .. }
            | FsRequest::Mkdir { path, .. } => seen.push(path.clone()),
            FsRequest::Rename {
                old_path, new_path, ..
            } => seen.extend([old_path.clone(), new_path.clone()]),
            FsRequest::Symlink {
                target, link_path, ..
            } => seen.extend([target.clone(), link_path.clone()]),
            _ => {}
        }
        Err(FsError::errno(Errno::NoEnt))
    }
}

/// A module that makes one call for each `(call, name)` in `cases` under the folder at fd 3, and
/// writes the errno of each, one byte apiece, to stdout. A call is `open`, `mkdir`, `rename` (of
/// `ok` to the name), `symlink` (named the name, leading to `ok`), or `link_to` (named `lnk`,
/// leading to the name).
fn names_program(cases: &[(&str, &str)]) -> Vec<u8> {
    let mut data = String::new();
    let mut body = String::new();
    let mut at = 1024;
    for (i, (call, name)) in cases.iter().enumerate() {
        data.push_str(&format!("(data (i32.const {at}) \"{name}\")\n"));
        let len = name.len();
        let made = match *call {
            "open" => format!(
                "(call $path_open (i32.const 3) (i32.const 0) (i32.const {at}) (i32.const {len}) \
                 (i32.const 0) (i64.const 2) (i64.const 0) (i32.const 0) (i32.const 24))"
            ),
            "mkdir" => format!(
                "(call $path_create_directory (i32.const 3) (i32.const {at}) (i32.const {len}))"
            ),
            "rename" => format!(
                "(call $path_rename (i32.const 3) (i32.const 900) (i32.const 2) (i32.const 3) \
                 (i32.const {at}) (i32.const {len}))"
            ),
            "symlink" => format!(
                "(call $path_symlink (i32.const 900) (i32.const 2) (i32.const 3) \
                 (i32.const {at}) (i32.const {len}))"
            ),
            "link_to" => format!(
                "(call $path_symlink (i32.const {at}) (i32.const {len}) (i32.const 3) \
                 (i32.const 910) (i32.const 3))"
            ),
            other => panic!("{other}"),
        };
        body.push_str(&format!("(i32.store8 (i32.const {}) {made})\n", 512 + i));
        at += len + 8;
    }
    wat::parse_str(format!(
        r#"(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "path_create_directory"
    (func $path_create_directory (param i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "path_rename"
    (func $path_rename (param i32 i32 i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "path_symlink"
    (func $path_symlink (param i32 i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (data (i32.const 900) "ok")
  (data (i32.const 910) "lnk")
  {data}
  (func (export "_start")
    {body}
    (i32.store (i32.const 0) (i32.const 512))
    (i32.store (i32.const 4) (i32.const {n}))
    (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))))"#,
        n = cases.len()
    ))
    .unwrap()
}

#[test]
fn a_name_a_windows_folder_reads_as_a_device_never_reaches_a_mount_the_caller_serves() {
    // Each of these names opens something other than a file of that name when a provider joins
    // it onto a Windows folder: a device, with or without an extension and in any case, a name
    // Windows trims, or a drive or a stream. The rule holds on every host.
    let refused = [
        ("open", "CON"),
        ("open", "nul"),
        ("open", "Aux.txt"),
        ("open", "sub/prn.tar.gz"),
        ("open", "COM1"),
        ("open", "lpt9.log"),
        ("open", "CONIN$"),
        ("open", "conout$"),
        ("open", "con .txt"),
        ("open", "trailing."),
        ("open", "trailing "),
        ("open", "dir./inside"),
        ("open", "c:x"),
        ("open", "x:stream"),
        ("mkdir", "LPT1"),
        ("rename", "Nul"),
        ("symlink", "CON"),
        ("symlink", "a:b"),
        ("link_to", "CON"),
        ("link_to", "../con/y"),
        ("link_to", "aux.txt"),
        ("link_to", "dir."),
    ];
    // Names that only look like them reach the provider, which finds none of them.
    let served = [
        ("open", "CONFIG"),
        ("open", "con-notes.txt"),
        ("open", "COM10"),
        ("open", "LPT"),
        ("open", "a.b"),
        ("open", ".hidden"),
        ("open", "...x"),
        ("open", "sub/./x"),
        ("mkdir", "console"),
    ];
    let cases: Vec<(&str, &str)> = refused.iter().chain(served.iter()).copied().collect();
    let provider = Arc::new(RecordsPaths::default());
    let mut opts = RunOptions::default();
    opts.mounts = vec![Mount::writable(
        MountSource::Provider(provider.clone()),
        "/work",
    )];
    let wv = front_door();
    let done = wv
        .run_wasm(&names_program(&cases), &["names"], opts)
        .unwrap();
    let errnos: Vec<(&str, u8)> = cases
        .iter()
        .zip(done.stdout.iter())
        .map(|((_, name), errno)| (*name, *errno))
        .collect();
    let want: Vec<(&str, u8)> = refused
        .iter()
        .map(|(_, name)| (*name, Errno::Inval as u8))
        .chain(served.iter().map(|(_, name)| (*name, Errno::NoEnt as u8)))
        .collect();
    assert_eq!(errnos, want);
    let seen = provider.0.lock().unwrap().clone();
    let reached = |name: &str| {
        let last = name.rsplit('/').next().unwrap();
        seen.iter().any(|p| p.split('/').any(|part| part == last))
    };
    for (_, name) in refused {
        assert!(!reached(name), "{name} reached the provider: {seen:?}");
    }
    for (_, name) in served {
        assert!(reached(name), "{name}: {seen:?}");
    }

    // A mount in memory is wasiverse's own and joins no name onto a folder, so it keeps them.
    let mut memory = RunOptions::default();
    memory.mounts = vec![Mount::writable(
        MountSource::Memory(BTreeMap::new()),
        "/work",
    )];
    let kept = wv
        .run_wasm(
            &names_program(&[("mkdir", "CON"), ("mkdir", "trailing.")]),
            &["names"],
            memory,
        )
        .unwrap();
    assert_eq!(kept.stdout, vec![0, 0]);
}
