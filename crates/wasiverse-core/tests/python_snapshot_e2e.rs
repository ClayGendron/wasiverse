#![forbid(unsafe_code)]
//! End-to-end execution of the staged `python-snapshot.wasm` + `python-stdlib.zip` (the Python
//! set built from this tree, in `build/artifacts`) through `wasiverse-core` (`run`,
//! `SessionMachine`, `Snapshot` prepare/checkpoint/save/load, `host::call` door, and `MemFs` +
//! `ZipFs` stdlib mounting).

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use tempfile::TempDir;
use wasiverse_catalog::sha256_reader;
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{Entrypoint, PoolConfig, RunConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::{CoreError, Termination};
use wasiverse_core::session::{SessionEnd, TurnConfig};
use wasiverse_core::snapshot::Snapshot;
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::step::{HostReply, HostRequest};
use wasiverse_core::wasi_p1::{Determinism, MemFs, MountBackend, MountSpec, ZipFs};

fn artifact_paths() -> Option<(PathBuf, PathBuf)> {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).parent()?.parent()?;
    let art = root.join("build").join("artifacts");
    let snap = art.join("python-snapshot.wasm");
    let zip = art.join("python-stdlib.zip");
    if snap.is_file() && zip.is_file() {
        Some((snap, zip))
    } else {
        None
    }
}

fn python_mounts(stdlib_zip: &Path) -> Vec<MountSpec> {
    let lib_fs = MemFs::new(false, 256 * 1024 * 1024);
    lib_fs
        .add_readonly_host_file("python315.zip", stdlib_zip.to_path_buf())
        .expect("register python315.zip file-backed entry");

    let tmp_fs = MemFs::new(true, 64 * 1024 * 1024);
    let mut mounts = vec![
        MountSpec::new(
            "/tmp".to_string(),
            true,
            MountBackend::Inline(tmp_fs.into_arc()),
        ),
        MountSpec::builtin(
            "/usr/local/lib".to_string(),
            MountBackend::Inline(lib_fs.into_arc()),
        ),
    ];

    if let Ok(mpl_fs) = ZipFs::from_inner_member(stdlib_zip, "matplotlib/mpl-data.zip") {
        mounts.push(MountSpec::builtin(
            "/usr/local/lib/python315.zip/matplotlib/mpl-data".to_string(),
            MountBackend::Inline(mpl_fs.into_arc()),
        ));
    }
    mounts
}

fn base_python_env() -> BTreeMap<String, String> {
    let mut env = BTreeMap::new();
    env.insert("HOME".to_string(), "/tmp/.home-wasiverse".to_string());
    env.insert("TMPDIR".to_string(), "/tmp".to_string());
    env.insert("PYTHONTZPATH".to_string(), String::new());
    env
}

const PYTHON: &str = "/usr/local/bin/python.wasm";

/// A one-shot run of `python -c code`.
fn python_run(code: &str, stdlib_zip: &Path) -> RunConfig {
    RunConfig {
        entrypoint: Entrypoint::ReactorRun,
        args: vec![PYTHON.to_string(), "-c".to_string(), code.to_string()],
        env: base_python_env(),
        mounts: python_mounts(stdlib_zip),
        max_memory_bytes: Some(512 * 1024 * 1024),
        ..RunConfig::default()
    }
}

fn python_session(stdlib_zip: &Path) -> SessionConfig {
    SessionConfig {
        args: vec![PYTHON.to_string()],
        env: base_python_env(),
        mounts: python_mounts(stdlib_zip),
        max_memory_bytes: Some(512 * 1024 * 1024),
        ..SessionConfig::default()
    }
}

fn turn(code: &[u8]) -> TurnConfig {
    TurnConfig {
        code: code.to_vec(),
        fuel_slice: 10_000_000,
        ..TurnConfig::default()
    }
}

fn slept(seq: u64, _: HostRequest) -> HostReply {
    HostReply::Slept { seq }
}

#[test]
fn python_snapshot_runs_session_snapshot_and_door_end_to_end() {
    let Some((snap_wasm, stdlib_zip)) = artifact_paths() else {
        let required = std::env::var("WASIVERSE_REQUIRE_TREE_PYTHON_SET").is_ok_and(|v| v == "1");
        assert!(
            !required,
            "build/artifacts has no Python set, and this run is to have one"
        );
        eprintln!("skipping python_snapshot e2e: build/artifacts/python-snapshot.wasm not present");
        return;
    };

    // Keep compiled .cwasm in a persistent local cache under build/wasiverse-test-cache so repeated
    // runs reuse the compiled native module via deserialize_open_file instead of recompiling.
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap();
    let cache_dir = root.join("build").join("wasiverse-test-cache");
    std::fs::create_dir_all(&cache_dir).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&cache_dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    }

    let pool = PoolConfig {
        total_core_instances: 2,
        max_memory_size: 512 * 1024 * 1024,
        memory_guaranteed_dense_image_size: 64 * 1024 * 1024,
        linear_memory_keep_resident: 4 * 1024 * 1024,
        ..PoolConfig::default()
    };
    let sandbox = SandboxEngine::with_ticker(
        pool,
        CacheConfig {
            dir: Some(cache_dir),
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .expect("create sandbox engine");

    let (module, snap_sha) = sandbox
        .load_or_compile_wasm_file(&snap_wasm, None, || None)
        .expect("compile or load python-snapshot.wasm");
    let pre = sandbox
        .prepare_module(&module, true)
        .expect("validate and pre-link python-snapshot.wasm");

    // 1. One-shot `run` with stdlib zip import and deterministic output
    let out = sandbox
        .run_sync(
            pre.clone(),
            RunConfig {
                determinism: Determinism::deterministic([7u8; 32]),
                ..python_run(
                    "import json, math; print(json.dumps({'v': int(math.sqrt(144))}))",
                    &stdlib_zip,
                )
            },
            slept,
        )
        .expect("run python-snapshot");
    assert_eq!(
        out.termination,
        Termination::Exited(0),
        "stderr: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), r#"{"v": 12}"#);
    assert!(out.fuel_used.unwrap_or(0) > 1_000_000);

    // 2. Host door round-trip (`import _host; _host.call(b"ping")`)
    let mut seen_door = Vec::new();
    let door_out = sandbox
        .run_sync(
            pre.clone(),
            RunConfig {
                host_door_enabled: true,
                ..python_run(
                    "import _host; r = _host.call(b'ping'); print(r.decode())",
                    &stdlib_zip,
                )
            },
            |seq, req| match req {
                HostRequest::ToolCall { frame } => {
                    seen_door.push(frame);
                    HostReply::ToolCall {
                        seq,
                        response: Some(b"pong-from-rust".to_vec()),
                    }
                }
                _ => HostReply::Slept { seq },
            },
        )
        .expect("door run");
    assert_eq!(
        door_out.termination,
        Termination::Exited(0),
        "stderr: {}",
        String::from_utf8_lossy(&door_out.stderr)
    );
    assert_eq!(seen_door, vec![b"ping".to_vec()]);
    assert_eq!(
        String::from_utf8_lossy(&door_out.stdout).trim(),
        "pong-from-rust"
    );

    // 3. Persistent SessionMachine across multiple turns + checkpoint + save/load + restore.
    let mut session = sandbox
        .open_session(pre.clone(), python_session(&stdlib_zip), slept)
        .expect("open session");

    let t1 = session
        .run_turn(turn(b"x = 21 * 2\nprint(x)\n"), slept)
        .expect("turn 1");
    assert_eq!(t1.termination, Termination::Exited(0));
    assert_eq!(String::from_utf8_lossy(&t1.stdout).trim(), "42");
    assert!(!t1.ended_session);

    let t2 = session
        .run_turn(turn(b"print(x + 8)\n"), slept)
        .expect("turn 2");
    assert_eq!(t2.termination, Termination::Exited(0));
    assert_eq!(String::from_utf8_lossy(&t2.stdout).trim(), "50");

    // Checkpoint the live session, save it, reload it, and restore it into a fresh session.
    let stdlib_sha = sha256_reader(
        std::fs::File::open(&stdlib_zip).unwrap(),
        "python-stdlib.zip",
    )
    .unwrap();
    let checkpoint = session
        .checkpoint(SnapshotProvenance {
            program: "python".to_string(),
            binary_sha256: snap_sha.clone(),
            library_sha256: stdlib_sha.clone(),
            home: "/tmp/.home-wasiverse".to_string(),
            sandbox_paths: vec!["/usr/local/lib".to_string()],
            env_names: vec![
                "HOME".to_string(),
                "PYTHONTZPATH".to_string(),
                "TMPDIR".to_string(),
            ],
            parent_memory_sha256: None,
            made_at: "2026-12-13T00:00:00Z".to_string(),
        })
        .expect("checkpoint session");

    let snap_tmp = TempDir::new().unwrap();
    let snap_dir = snap_tmp.path().join("snaps");
    std::fs::create_dir_all(&snap_dir).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&snap_dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    let snap_file = snap_dir.join("ckpt.wpsnap");
    checkpoint.save(&snap_file).expect("save snapshot");
    let reloaded = Snapshot::load(&snap_file).expect("load snapshot");
    reloaded
        .check("python", &snap_sha, &stdlib_sha, Some(512 * 1024 * 1024))
        .expect("check reloaded snapshot");

    // Verify open-FD refusal during checkpoint
    let open_res = session
        .run_turn(
            turn(b"_f = open('/usr/local/lib/python315.zip', 'rb')\n"),
            slept,
        )
        .expect("open file in session");
    assert_eq!(open_res.termination, Termination::Exited(0));
    let ckpt_err = session.checkpoint(SnapshotProvenance {
        program: "python".to_string(),
        binary_sha256: snap_sha.clone(),
        library_sha256: stdlib_sha.clone(),
        home: "/tmp/.home-wasiverse".to_string(),
        sandbox_paths: vec![],
        env_names: vec![],
        parent_memory_sha256: None,
        made_at: "2026-12-13T00:00:00Z".to_string(),
    });
    assert!(matches!(
        ckpt_err,
        Err(CoreError::SnapshotFailed { ref reason, .. }) if reason == "open file"
    ));

    session.close();
    assert_eq!(session.ended(), Some(&SessionEnd::Closed));

    // Restore the reloaded checkpoint into a fresh session: `x == 42` is still there.
    let mut restored_session = sandbox
        .open_session(
            pre,
            SessionConfig {
                snapshot_image: Some(reloaded.shared_image()),
                ..python_session(&stdlib_zip)
            },
            slept,
        )
        .expect("open restored session");
    let t_restored = restored_session
        .run_turn(turn(b"print('restored', x)\n"), slept)
        .expect("turn on restored checkpoint");
    assert_eq!(t_restored.termination, Termination::Exited(0));
    assert_eq!(
        String::from_utf8_lossy(&t_restored.stdout).trim(),
        "restored 42"
    );

    // 4. Exercise suspendable TurnStepMachine + quit (256..=511) ending the session cleanly.
    let mut step_turn = restored_session
        .start_turn_step(turn(b"print('bye'); quit(3)\n"))
        .expect("start_turn_step");
    let mut reply = None;
    let finished = loop {
        match step_turn.step(reply.take()).expect("step turn") {
            wasiverse_core::session::TurnStep::NeedsHost { seq, .. } => {
                reply = Some(HostReply::Slept { seq });
            }
            wasiverse_core::session::TurnStep::Yielded => {}
            wasiverse_core::session::TurnStep::Done(fin) => break fin,
        }
    };
    let t_quit = restored_session.finish_turn_step(finished);
    assert_eq!(t_quit.termination, Termination::Exited(3));
    assert_eq!(String::from_utf8_lossy(&t_quit.stdout).trim(), "bye");
    assert!(t_quit.ended_session);
    assert_eq!(restored_session.ended(), Some(&SessionEnd::Quit));

    // 5. Exercise prepare_snapshot (prelude snapshot) + loading from a normal 0755 directory +
    //    matplotlib/mpl-data inner-member ZipFs reads.
    let pre_again = sandbox
        .prepare_module(&module, true)
        .expect("re-prepare module");
    let prelude_snap = sandbox
        .prepare_snapshot(
            pre_again.clone(),
            python_session(&stdlib_zip),
            "PRELUDE_VAL = 99\n",
            SnapshotProvenance {
                program: "python".to_string(),
                binary_sha256: snap_sha.clone(),
                library_sha256: stdlib_sha.clone(),
                home: "/tmp/.home-wasiverse".to_string(),
                sandbox_paths: vec!["/usr/local/lib".to_string()],
                env_names: vec![],
                made_at: "2026-12-14T00:00:00Z".to_string(),
                ..SnapshotProvenance::default()
            },
            slept,
        )
        .expect("prepare_snapshot");
    let normal_dir = snap_tmp.path().join("normal_0755");
    std::fs::create_dir_all(&normal_dir).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&normal_dir, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    let prelude_path = normal_dir.join("prelude.wpsnap");
    prelude_snap.save(&prelude_path).expect("save in 0755 dir");
    let loaded_prelude = Snapshot::load(&prelude_path).expect("load from 0755 dir");

    // Verify reading a file from matplotlib/mpl-data (served by ZipFs::from_inner_member) and
    // accessing PRELUDE_VAL inside a run started from the prelude snapshot.
    let pre_out = sandbox
        .run_sync(
            pre_again,
            RunConfig {
snapshot_image: Some(loaded_prelude.shared_image()),
                ..python_run("import os; p = '/usr/local/lib/python315.zip/matplotlib/mpl-data/matplotlibrc'; print(PRELUDE_VAL, os.path.isfile(p) if os.path.isdir('/usr/local/lib/python315.zip/matplotlib/mpl-data') else 'no-mpl')", &stdlib_zip)
},
            slept,
        )
        .expect("run from prelude snapshot");
    assert_eq!(
        pre_out.termination,
        Termination::Exited(0),
        "stderr: {}",
        String::from_utf8_lossy(&pre_out.stderr)
    );
    let out_str = String::from_utf8_lossy(&pre_out.stdout);
    assert_eq!(
        out_str.trim(),
        "99 True",
        "expected PRELUDE_VAL=99 and matplotlibrc present via ZipFs, got {out_str:?}"
    );
}
