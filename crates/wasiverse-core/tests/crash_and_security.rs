#![forbid(unsafe_code)]
//! Comprehensive single-slot crash containment (all 12 cases), hostile-guest defense, import
//! allowlist, Host Door bounds, grant-overlap cache refusal, and weak EpochTicker tests.

use std::sync::Arc;
use std::time::Duration;
use tempfile::TempDir;
use wasiverse_catalog::{
    ArtifactFile, CatalogManifest, ExecModel, ProgramEntry, current_host_platform, sha256_hex,
};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{
    Entrypoint, HostGrant, OutputConfig, PoolConfig, RunConfig, SessionConfig,
};
use wasiverse_core::door::{DOOR_HOST_FAULT, DOOR_NO_HOST, DOOR_OK};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::{CoreError, Termination};
use wasiverse_core::grants::{
    GrantJudgeContext, check_snapshot_dir_against_writable_grants, judge_host_grants,
};
use wasiverse_core::session::{
    Closing, Expired, SessionEnd, ShutdownOutcome, TurnConfig, TurnStep,
};
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::step::{HostReply, HostRequest, Step, StepPhase};
use wasiverse_core::wasi_p1::{
    DirPage, FileStat, FileType, FsError, FsReply, FsRequest, MountBackend, MountSpec, OpenedHandle,
};

fn test_engine(ticker: EpochTicker) -> SandboxEngine {
    SandboxEngine::with_ticker(
        PoolConfig::single_slot(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        ticker,
    )
    .expect("single-slot sandbox engine")
}

fn verify_slot_reusable(sandbox: &SandboxEngine) {
    let ok_wasm = wat::parse_str(r#"(module (func (export "_start")))"#).unwrap();
    let res = sandbox
        .run_wasm(
            &ok_wasm,
            RunConfig {
                entrypoint: Entrypoint::Command,
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .expect("slot must remain usable after crash");
    assert_eq!(res.termination, Termination::Exited(0));
}

#[test]
fn twelve_single_slot_crash_containment_cases() {
    let ticker = EpochTicker::manual();
    let sandbox = test_engine(ticker.clone());

    // Case 1: unreachable trap
    let w1 = wat::parse_str(r#"(module (func (export "_start") unreachable))"#).unwrap();
    let r1 = sandbox
        .run_wasm(&w1, RunConfig::default(), |seq, _| HostReply::Slept { seq })
        .unwrap();
    assert!(matches!(r1.termination, Termination::Trap(_)));
    verify_slot_reusable(&sandbox);

    // Case 2: integer divide by zero
    let w2 = wat::parse_str(
        r#"(module (func (export "_start") (drop (i32.div_s (i32.const 1) (i32.const 0)))))"#,
    )
    .unwrap();
    let r2 = sandbox
        .run_wasm(&w2, RunConfig::default(), |seq, _| HostReply::Slept { seq })
        .unwrap();
    assert_eq!(
        r2.termination.trapped_string().as_deref(),
        Some("integer divide by zero")
    );
    verify_slot_reusable(&sandbox);

    // Case 3: out-of-bounds memory access
    let w3 = wat::parse_str(
        r#"(module (memory (export "memory") 1) (func (export "_start") (drop (i32.load (i32.const 70000)))))"#,
    )
    .unwrap();
    let r3 = sandbox
        .run_wasm(&w3, RunConfig::default(), |seq, _| HostReply::Slept { seq })
        .unwrap();
    assert_eq!(
        r3.termination.trapped_string().as_deref(),
        Some("out of bounds memory access")
    );
    verify_slot_reusable(&sandbox);

    // Case 4: stack overflow via unbounded recursion
    let w4 = wat::parse_str(r#"(module (func $f (call $f)) (func (export "_start") (call $f)))"#)
        .unwrap();
    let r4 = sandbox
        .run_wasm(&w4, RunConfig::default(), |seq, _| HostReply::Slept { seq })
        .unwrap();
    assert_eq!(
        r4.termination.trapped_string().as_deref(),
        Some("stack overflow")
    );
    verify_slot_reusable(&sandbox);

    // Case 5: OutOfFuel in infinite loop (including fuel_slice yields)
    let w5 = wat::parse_str(r#"(module (func (export "_start") (loop $l (br $l))))"#).unwrap();
    let r5 = sandbox
        .run_wasm(
            &w5,
            RunConfig {
                max_fuel: Some(50_000),
                fuel_slice: 10_000,
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(r5.termination, Termination::OutOfFuel);
    assert_eq!(
        r5.termination.trapped_string().as_deref(),
        Some("out of fuel")
    );
    assert_eq!(r5.fuel_used, Some(50_000));
    verify_slot_reusable(&sandbox);

    // Case 6: OutOfFuel inside host_alloc.call_async
    let w6 = wat::parse_str(
        r#"
        (module
          (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "host_alloc") (param i32) (result i32)
            (loop $spin (br $spin))
            (i32.const 1024))
          (func (export "_start")
            (drop (call $door (i32.const 0) (i32.const 4) (i32.const 16) (i32.const 20))))
        )"#,
    )
    .unwrap();
    let r6 = sandbox
        .run_wasm(
            &w6,
            RunConfig {
                host_door_enabled: true,
                max_fuel: Some(25_000),
                fuel_slice: 5_000,
                ..RunConfig::default()
            },
            |seq, _| HostReply::ToolCall {
                seq,
                response: Some(b"reply".to_vec()),
            },
        )
        .unwrap();
    assert_eq!(r6.termination, Termination::OutOfFuel);
    verify_slot_reusable(&sandbox);

    // Case 7: Epoch interrupt (Deadline) triggered deterministically via EpochTicker::manual()
    let (m7, _) = sandbox.load_or_compile_wasm(&w5, None).unwrap();
    let pre7 = sandbox.prepare_module(&m7, false).unwrap();
    let mut mach7 = sandbox
        .start_step_machine(
            pre7,
            RunConfig {
                max_fuel: None,
                fuel_slice: 10_000,
                deadline: Some(std::time::Duration::from_millis(20)),
                ..RunConfig::default()
            },
        )
        .unwrap();
    let first_step = mach7.step(None).unwrap();
    assert!(matches!(first_step, Step::Yielded { .. }));
    // Advance manual ticker past deadline ticks (0 wall-clock sleep).
    ticker.advance(5);
    let mut final_out = None;
    for _ in 0..10 {
        match mach7.step(None).unwrap() {
            Step::Done(out) => {
                final_out = Some(out);
                break;
            }
            Step::Yielded { .. } => {}
            Step::NeedsHost { .. } => panic!("unexpected host request"),
        }
    }
    let out7 = final_out.expect("deadline must fire");
    assert_eq!(out7.termination, Termination::Deadline);
    assert_eq!(out7.fuel_used, None);
    verify_slot_reusable(&sandbox);

    // Case 8: MemoryLimitExceeded via unbounded memory.grow -> unreachable on failure
    let w8 = wat::parse_str(
        r#"
        (module
          (memory (export "memory") 1)
          (func (export "_start")
            (if (i32.eq (memory.grow (i32.const 100)) (i32.const -1))
              (then unreachable)))
        )"#,
    )
    .unwrap();
    let r8 = sandbox
        .run_wasm(
            &w8,
            RunConfig {
                max_memory_bytes: Some(2 * 65536),
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(r8.termination, Termination::MemoryLimitExceeded);
    verify_slot_reusable(&sandbox);

    // Verify caught MemoryError does NOT get turned into MemoryLimitExceeded!
    let w8_caught = wat::parse_str(
        r#"
        (module
          (memory (export "memory") 1)
          (func (export "_start")
            (drop (memory.grow (i32.const 100))))
        )"#,
    )
    .unwrap();
    let r8_caught = sandbox
        .run_wasm(
            &w8_caught,
            RunConfig {
                max_memory_bytes: Some(2 * 65536),
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(r8_caught.termination, Termination::Exited(0));
    verify_slot_reusable(&sandbox);

    // Case 9: Uncaught Wasm EH exception (`throw` outside `try_table`)
    let w9 = wat::parse_str(
        r#"
        (module
          (tag $e)
          (func (export "_start") (throw $e))
        )"#,
    )
    .unwrap();
    let r9 = sandbox
        .run_wasm(&w9, RunConfig::default(), |seq, _| HostReply::Slept { seq })
        .unwrap();
    assert_eq!(r9.termination, Termination::UncaughtException);
    assert_eq!(
        r9.termination.trapped_string().as_deref(),
        Some("uncaught exception")
    );
    verify_slot_reusable(&sandbox);

    // Case 10: Trap inside host_alloc.call_async during a door call
    let w10 = wat::parse_str(
        r#"
        (module
          (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "host_alloc") (param i32) (result i32) unreachable)
          (func (export "_start")
            (drop (call $door (i32.const 0) (i32.const 4) (i32.const 16) (i32.const 20))))
        )"#,
    )
    .unwrap();
    let r10 = sandbox
        .run_wasm(
            &w10,
            RunConfig {
                host_door_enabled: true,
                ..RunConfig::default()
            },
            |seq, _| HostReply::ToolCall {
                seq,
                response: Some(b"ok".to_vec()),
            },
        )
        .unwrap();
    assert!(matches!(r10.termination, Termination::Trap(_)));
    verify_slot_reusable(&sandbox);

    // Case 11: proc_exit(42) and proc_exit(255) status masking
    for code in [42i32, 255i32, 300i32] {
        let w11 = wat::parse_str(format!(
            r#"(module
                (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
                (func (export "_start") (call $exit (i32.const {code}))))"#
        ))
        .unwrap();
        let r11 = sandbox
            .run_wasm(&w11, RunConfig::default(), |seq, _| HostReply::Slept {
                seq,
            })
            .unwrap();
        assert_eq!(r11.termination, Termination::Exited((code & 0xff) as u8));
    }
    verify_slot_reusable(&sandbox);

    // Case 12: Drop mid-suspend 100x on a 1-slot pool
    let w12 = wat::parse_str(
        r#"
        (module
          (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
          (func (export "_start")
            (drop (call $door (i32.const 0) (i32.const 2) (i32.const 16) (i32.const 20))))
        )"#,
    )
    .unwrap();
    let (m12, _) = sandbox.load_or_compile_wasm(&w12, None).unwrap();
    let pre12 = sandbox.prepare_module(&m12, true).unwrap();
    for _ in 0..100 {
        let mut mach = sandbox
            .start_step_machine(
                pre12.clone(),
                RunConfig {
                    host_door_enabled: true,
                    ..RunConfig::default()
                },
            )
            .unwrap();
        let step = mach.step(None).unwrap();
        assert!(matches!(step, Step::NeedsHost { .. }));
        drop(mach);
    }
    verify_slot_reusable(&sandbox);
}

#[test]
fn validate_imports_enforces_two_channel_wall() {
    let sandbox = test_engine(EpochTicker::manual());

    // Third-channel function import rejected
    let third_chan =
        wat::parse_str(r#"(module (import "evil" "escape" (func)) (func (export "_start")))"#)
            .unwrap();
    let err = sandbox
        .run_wasm(&third_chan, RunConfig::default(), |seq, _| {
            HostReply::Slept { seq }
        })
        .unwrap_err();
    assert!(matches!(err, CoreError::DisallowedImport { .. }));

    // Non-function imports (global, memory, table) rejected
    let mem_imp = wat::parse_str(
        r#"(module (import "wasi_snapshot_preview1" "memory" (memory 1)) (func (export "_start")))"#,
    )
    .unwrap();
    assert!(matches!(
        sandbox.run_wasm(&mem_imp, RunConfig::default(), |seq, _| HostReply::Slept {
            seq
        }),
        Err(CoreError::DisallowedImport { .. })
    ));

    // Host door rejected when not enabled
    let door_imp = wat::parse_str(
        r#"(module (import "wasiverse_host" "call" (func (param i32 i32 i32 i32) (result i32))) (func (export "_start")))"#,
    )
    .unwrap();
    assert!(matches!(
        sandbox.run_wasm(&door_imp, RunConfig::default(), |seq, _| HostReply::Slept {
            seq
        }),
        Err(CoreError::DisallowedImport { .. })
    ));
}

#[test]
fn host_door_enforces_precopy_cap_reentrancy_and_oob_bounds() {
    let sandbox = test_engine(EpochTicker::manual());

    // 1. Over-cap request returns HOST_FAULT (-2) with ZERO host invocations
    let over_cap = wat::parse_str(
        r#"
        (module
          (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
          (func (export "run") (result i32)
            (call $door (i32.const 0) (i32.const 200) (i32.const 16) (i32.const 20)))
        )"#,
    )
    .unwrap();
    let mut calls = 0usize;
    let out = sandbox
        .run_wasm(
            &over_cap,
            RunConfig {
                entrypoint: Entrypoint::NamedExport("run".to_string()),
                host_door_enabled: true,
                max_host_call_bytes: Some(100),
                ..RunConfig::default()
            },
            |seq, _| {
                calls += 1;
                HostReply::ToolCall {
                    seq,
                    response: Some(b"ok".to_vec()),
                }
            },
        )
        .unwrap();
    assert_eq!(calls, 0);
    assert_eq!(
        out.termination,
        Termination::Exited((DOOR_HOST_FAULT & 0xff) as u8)
    );

    // 2. Re-entrant door call inside host_alloc is refused with HOST_FAULT (-2)
    let reentrant = wat::parse_str(
        r#"
        (module
          (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (global $inner (mut i32) (i32.const 0))
          (func (export "host_alloc") (param i32) (result i32)
            (global.set $inner (call $door (i32.const 0) (i32.const 1) (i32.const 32) (i32.const 36)))
            (i32.const 1024))
          (func (export "run") (result i32)
            (drop (call $door (i32.const 0) (i32.const 4) (i32.const 16) (i32.const 20)))
            (global.get $inner))
        )"#,
    )
    .unwrap();
    let mut door_calls = 0usize;
    let out_re = sandbox
        .run_wasm(
            &reentrant,
            RunConfig {
                entrypoint: Entrypoint::NamedExport("run".to_string()),
                host_door_enabled: true,
                ..RunConfig::default()
            },
            |seq, _| {
                door_calls += 1;
                HostReply::ToolCall {
                    seq,
                    response: Some(b"hello".to_vec()),
                }
            },
        )
        .unwrap();
    assert_eq!(door_calls, 1);
    assert_eq!(
        out_re.termination,
        Termination::Exited((DOOR_HOST_FAULT & 0xff) as u8)
    );

    // 3. Out-of-bounds pointer returned by host_alloc is rejected safely
    let oob_alloc = wat::parse_str(
        r#"
        (module
          (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "host_alloc") (param i32) (result i32) (i32.const 65535))
          (func (export "run") (result i32)
            (call $door (i32.const 0) (i32.const 2) (i32.const 16) (i32.const 20)))
        )"#,
    )
    .unwrap();
    let out_oob = sandbox
        .run_wasm(
            &oob_alloc,
            RunConfig {
                entrypoint: Entrypoint::NamedExport("run".to_string()),
                host_door_enabled: true,
                ..RunConfig::default()
            },
            |seq, _| HostReply::ToolCall {
                seq,
                response: Some(b"12345".to_vec()),
            },
        )
        .unwrap();
    assert_eq!(
        out_oob.termination,
        Termination::Exited((DOOR_HOST_FAULT & 0xff) as u8)
    );

    // 4. Valid door roundtrip returns DOOR_OK (0)
    let good = wat::parse_str(
        r#"
        (module
          (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
          (func (export "run") (result i32)
            (call $door (i32.const 0) (i32.const 2) (i32.const 16) (i32.const 20)))
        )"#,
    )
    .unwrap();
    let out_ok = sandbox
        .run_wasm(
            &good,
            RunConfig {
                entrypoint: Entrypoint::NamedExport("run".to_string()),
                host_door_enabled: true,
                ..RunConfig::default()
            },
            |seq, req| {
                assert!(matches!(req, HostRequest::ToolCall { .. }));
                HostReply::ToolCall {
                    seq,
                    response: Some(b"pong".to_vec()),
                }
            },
        )
        .unwrap();
    assert_eq!(out_ok.termination, Termination::Exited(DOOR_OK as u8));
    assert_ne!(DOOR_NO_HOST, DOOR_OK);
}

#[test]
fn step_machine_protocol_violations_and_fuel_zero() {
    let sandbox = test_engine(EpochTicker::manual());
    let wasm = wat::parse_str(r#"(module (func (export "_start")))"#).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, false).unwrap();

    // max_fuel = Some(0) exits immediately with OutOfFuel and fuel_used = Some(0)
    let mut mach = sandbox
        .start_step_machine(
            pre.clone(),
            RunConfig {
                max_fuel: Some(0),
                ..RunConfig::default()
            },
        )
        .unwrap();
    assert_eq!(mach.phase(), StepPhase::Ready);
    // Replying when not awaiting host fails with ProtocolViolation
    assert!(matches!(
        mach.step(Some(HostReply::Slept { seq: 1 })),
        Err(CoreError::ProtocolViolation(_))
    ));
    let step = mach.step(None).unwrap();
    match step {
        Step::Done(out) => {
            assert_eq!(out.termination, Termination::OutOfFuel);
            assert_eq!(out.fuel_used, Some(0));
        }
        other => panic!("expected Done, got {other:?}"),
    }
    assert_eq!(mach.phase(), StepPhase::Done);
    // Stepping after Done returns ProtocolViolation
    assert!(matches!(
        mach.step(None),
        Err(CoreError::ProtocolViolation(_))
    ));
}

#[test]
fn grant_judge_refuses_cache_and_missing_ancestor_overlap() {
    let tmp = TempDir::new().unwrap();
    let parent = tmp.path().join("workspace");
    let nested_cache = parent.join("sub").join("cache");
    std::fs::create_dir_all(&parent).unwrap();

    // Writable grant at `parent` covers missing ancestor `parent/sub/cache` -> MUST be refused
    let ctx = GrantJudgeContext {
        explicit_cache_dir: Some(nested_cache.clone()),
        ..GrantJudgeContext::default()
    };
    let grant = HostGrant {
        host_path: parent.clone(),
        guest_path: "/work".to_string(),
        writable: true,
    };
    assert!(matches!(
        judge_host_grants(std::slice::from_ref(&grant), &ctx),
        Err(CoreError::InvalidGrant(_))
    ));

    // Read-only grant at same path is allowed
    let ro_grant = HostGrant {
        writable: false,
        ..grant
    };
    assert!(judge_host_grants(&[ro_grant], &ctx).is_ok());

    // Unrelated sibling writable grant is allowed
    let sibling = tmp.path().join("other");
    std::fs::create_dir_all(&sibling).unwrap();
    let ok_grant = HostGrant {
        host_path: sibling,
        guest_path: "/other".to_string(),
        writable: true,
    };
    assert!(judge_host_grants(&[ok_grant], &ctx).is_ok());
}

/// A compiled module is native code that a run loads, so no writable grant may reach the engine's
/// own cache folder: not the folder, a folder inside it, one above it, or any of them by a link.
/// The engine judges every grant against its cache, though the caller names no cache to the judge.
#[test]
#[cfg(all(feature = "os-fs", unix))]
fn no_writable_grant_reaches_the_engines_own_cache() {
    let tmp = TempDir::new().unwrap();
    let cache_dir = tmp.path().join("own").join("cache");
    std::fs::create_dir_all(cache_dir.join("inside")).unwrap();
    std::os::unix::fs::symlink(&cache_dir, tmp.path().join("link")).unwrap();
    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::single_slot(),
        CacheConfig {
            dir: Some(cache_dir.clone()),
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();
    let grant = |host_path: std::path::PathBuf, writable: bool| HostGrant {
        host_path,
        guest_path: "/work".to_string(),
        writable,
    };
    let ctx = GrantJudgeContext::default();
    // A way through a link that others' folders hold is refused for the link alone, before the
    // cache is looked at; either refusal keeps the grant out.
    for (path, why) in [
        (cache_dir.clone(), "compile cache"),
        (cache_dir.join("inside"), "compile cache"),
        (tmp.path().join("own"), "compile cache"),
        (tmp.path().join("link"), ""),
        (tmp.path().join("link").join("inside"), ""),
    ] {
        match sandbox.prepare_host_grants(&[grant(path.clone(), true)], &ctx) {
            Err(CoreError::InvalidGrant(m)) => assert!(m.contains(why), "{m}"),
            other => panic!("{}: {:?}", path.display(), other.map(|_| ())),
        }
    }
    assert!(
        sandbox
            .prepare_host_grants(&[grant(tmp.path().join("own"), false)], &ctx)
            .is_ok()
    );
}

#[test]
fn module_cache_rejects_unverified_cwasm_and_loads_verified_roundtrip() {
    let tmp = TempDir::new().unwrap();
    let cache_dir = tmp.path().join("cache");

    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::single_slot(),
        CacheConfig {
            dir: Some(cache_dir.clone()),
            verify_blake3_on_load: true,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();

    // Unverified precompiled bytes with mismatched SHA-256 are rejected before touching cache
    let bad_manifest = CatalogManifest {
        schema_version: 1,
        release_tag: "test-v0".to_string(),
        wasmtime_version: "51.0".to_string(),
        base_url: "https://example.invalid".to_string(),
        programs: vec![ProgramEntry {
            name: "test".to_string(),
            aliases: vec![],
            tier: 1,
            version: "0.1.0".to_string(),
            license: "MIT".to_string(),
            exec_model: ExecModel::Command,
            tools: false,
            sessions: false,
            snapshots: false,
            release_tag: None,
            precompiled_tag: None,
            description: "test".to_string(),
            files: vec![
                ArtifactFile {
                    role: "plain".to_string(),
                    local_path: "test.wasm".to_string(),
                    asset_name: "test.wasm".to_string(),
                    sha256: sha256_hex(b"guest"),
                    size_bytes: 5,
                    compressed_sha256: None,
                    compressed_size_bytes: None,
                    platform: None,
                    cpu_profile: None,
                    engine_compat_hash: None,
                    guest_role: None,
                },
                ArtifactFile {
                    role: "cwasm".to_string(),
                    local_path: "bad.cwasm".to_string(),
                    asset_name: "bad.cwasm".to_string(),
                    sha256: sha256_hex(b"different"),
                    size_bytes: 9,
                    compressed_sha256: None,
                    compressed_size_bytes: None,
                    platform: Some(current_host_platform().to_string()),
                    cpu_profile: Some("portable".to_string()),
                    engine_compat_hash: Some(
                        sandbox.module_cache().engine_compat_hash().to_string(),
                    ),
                    guest_role: Some("plain".to_string()),
                },
            ],
            patches: vec![],
            manuals: Default::default(),
            manual_sha256: Default::default(),
        }],
    };
    let bad = sandbox.module_cache().install_pinned_precompiled(
        &pin_of(&bad_manifest.programs[0]),
        None,
        b"corrupt native bytes".to_vec(),
    );
    assert!(matches!(bad, Err(CoreError::UnverifiedModule(_))));

    // Compile a real module -> written to guarded cache -> cleared from RAM -> reloaded via deserialize_open_file
    let wasm = wat::parse_str(r#"(module (func (export "_start")))"#).unwrap();
    let (_, digest) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    sandbox.module_cache().clear_memory();
    let loaded = sandbox
        .module_cache()
        .try_load_cached(sandbox.engine(), &digest)
        .unwrap();
    assert!(loaded.is_some());

    let report = sandbox.module_cache().verify_cache_integrity().unwrap();
    assert_eq!(report.total_files, 1);
    assert_eq!(report.verified_with_sidecar, 1);
    assert!(report.corrupted.is_empty());
}

#[test]
fn weak_epoch_ticker_does_not_leak_dropped_engines() {
    let ticker = EpochTicker::manual();
    assert_eq!(ticker.registered_count(), 0);
    {
        let _s1 = test_engine(ticker.clone());
        let _s2 = test_engine(ticker.clone());
        assert_eq!(ticker.registered_count(), 2);
        let _arc: Arc<_> = Arc::new(());
    }
    assert_eq!(ticker.registered_count(), 0);
}

#[test]
fn precompile_for_target_supports_portable_host_and_cross_arch() {
    let wasm = wat::parse_str(r#"(module (func (export "_start")))"#).unwrap();
    let pool = PoolConfig::single_slot();

    // Cross-arch target precompiles cleanly without instantiating locally when all-arch is enabled.
    #[cfg(feature = "all-arch")]
    {
        let cross = SandboxEngine::precompile_for_target(&pool, "aarch64-apple-darwin", &wasm)
            .expect("cross-compile aarch64-apple-darwin");
        assert!(!cross.is_empty());
    }

    // Host portable precompiled artifact loads directly through the guarded cache with zero compiles.
    let host_triple = wasiverse_core::host_target_triple().expect("supported host triple");
    let host_cwasm = SandboxEngine::precompile_for_target(&pool, host_triple, &wasm)
        .expect("precompile host portable");
    let cwasm_sha = sha256_hex(&host_cwasm);
    let cwasm_len = host_cwasm.len() as u64;
    let wasm_sha = sha256_hex(&wasm);

    let tmp = TempDir::new().unwrap();
    let sandbox = SandboxEngine::with_ticker(
        pool,
        CacheConfig {
            dir: Some(tmp.path().join("cache")),
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();
    let manifest = CatalogManifest {
        schema_version: 1,
        release_tag: "test-v0".to_string(),
        wasmtime_version: "51.0".to_string(),
        base_url: "https://example.invalid".to_string(),
        programs: vec![ProgramEntry {
            name: "test".to_string(),
            aliases: vec![],
            tier: 1,
            version: "0.1.0".to_string(),
            license: "MIT".to_string(),
            exec_model: ExecModel::Command,
            tools: false,
            sessions: false,
            snapshots: false,
            release_tag: None,
            precompiled_tag: None,
            description: "test".to_string(),
            files: vec![
                ArtifactFile {
                    role: "plain".to_string(),
                    local_path: "test.wasm".to_string(),
                    asset_name: "test.wasm".to_string(),
                    sha256: wasm_sha.clone(),
                    size_bytes: wasm.len() as u64,
                    compressed_sha256: None,
                    compressed_size_bytes: None,
                    platform: None,
                    cpu_profile: None,
                    engine_compat_hash: None,
                    guest_role: None,
                },
                ArtifactFile {
                    role: "cwasm".to_string(),
                    local_path: "test.cwasm".to_string(),
                    asset_name: "test.cwasm".to_string(),
                    sha256: cwasm_sha,
                    size_bytes: cwasm_len,
                    compressed_sha256: None,
                    compressed_size_bytes: None,
                    platform: Some(current_host_platform().to_string()),
                    cpu_profile: Some("portable".to_string()),
                    engine_compat_hash: Some(
                        sandbox.module_cache().engine_compat_hash().to_string(),
                    ),
                    guest_role: Some("plain".to_string()),
                },
            ],
            patches: vec![],
            manuals: Default::default(),
            manual_sha256: Default::default(),
        }],
    };
    let installed = sandbox.module_cache().install_pinned_precompiled(
        &pin_of(&manifest.programs[0]),
        None,
        host_cwasm,
    );
    // Only a build made for tests installs a pin the built-in catalog does not hold.
    if cfg!(not(feature = "test-switches")) {
        assert!(
            matches!(installed, Err(CoreError::UnverifiedModule(ref m)) if m.contains("built-in catalog")),
            "{installed:?}"
        );
        return;
    }
    installed.unwrap();
    // Hash-only cache load takes no `.wasm` bytes (compilation is impossible) and avoids racing
    // against process-wide `compiled` increments from parallel tests in the same test binary.
    let before = wasiverse_core::process::process().stats.snapshot();
    let loaded_mod = sandbox
        .module_cache()
        .try_load_cached(sandbox.engine(), &wasm_sha)
        .unwrap()
        .expect("ingested portable .cwasm must load from cache by sha256 alone");
    let after = wasiverse_core::process::process().stats.snapshot();
    assert!(after.loaded > before.loaded);
    let pre = sandbox.prepare_module(&loaded_mod, false).unwrap();
    let mut machine = sandbox
        .start_step_machine(pre, RunConfig::default())
        .unwrap();
    let out = loop {
        match machine.step(None).unwrap() {
            Step::Done(done) => break done,
            Step::Yielded { .. } => {}
            Step::NeedsHost { seq, .. } => {
                if let Step::Done(done) = machine.step(Some(HostReply::Slept { seq })).unwrap() {
                    break done;
                }
            }
        }
    };
    assert_eq!(out.termination.exit_code(), Some(0));
}

#[test]
fn validate_imports_rejects_global_table_and_tag_imports() {
    let sandbox = test_engine(EpochTicker::manual());
    let cases = [
        r#"(module (import "wasi_snapshot_preview1" "g" (global i32)) (func (export "_start")))"#,
        r#"(module (import "wasi_snapshot_preview1" "t" (table 1 funcref)) (func (export "_start")))"#,
        r#"(module (import "wasi_snapshot_preview1" "e" (tag (param i32))) (func (export "_start")))"#,
    ];
    for wat_src in cases {
        let wasm = wat::parse_str(wat_src).unwrap();
        assert!(
            matches!(
                sandbox.run_wasm(&wasm, RunConfig::default(), |seq, _| HostReply::Slept {
                    seq
                }),
                Err(CoreError::DisallowedImport { .. })
            ),
            "expected DisallowedImport for {wat_src}"
        );
    }
}

#[test]
fn pool_exhaustion_returns_error_and_recovers_on_drop() {
    let sandbox = test_engine(EpochTicker::manual());
    let busy_wat = r#"
    (module
      (func (export "_start")
        (local $i i32)
        (loop $l
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br_if $l (i32.lt_u (local.get $i) (i32.const 50000))))))
    "#;
    let wasm = wat::parse_str(busy_wat).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, false).unwrap();

    // First run occupies the single pool slot and yields mid-execution with non-zero monotonic fuel.
    let mut m1 = sandbox
        .start_step_machine(
            pre.clone(),
            RunConfig {
                entrypoint: Entrypoint::Command,
                fuel_slice: 1_000,
                ..RunConfig::default()
            },
        )
        .unwrap();
    let s1 = m1.step(None).unwrap();
    let f1 = match s1 {
        Step::Yielded { fuel_used } => fuel_used,
        other => panic!("expected first Step::Yielded, got {other:?}"),
    };
    assert!(f1 > 0, "Step::Yielded must report non-zero fuel_used");

    let s2 = m1.step(None).unwrap();
    let f2 = match s2 {
        Step::Yielded { fuel_used } => fuel_used,
        other => panic!("expected second Step::Yielded, got {other:?}"),
    };
    assert!(
        f2 > f1,
        "fuel_used must increase monotonically across yields"
    );

    // Second concurrent run on the 1-slot pool must fail cleanly with CoreError::PoolExhausted.
    let mut m2 = sandbox
        .start_step_machine(pre.clone(), RunConfig::default())
        .unwrap();
    let err = m2.step(None).unwrap_err();
    assert!(matches!(err, CoreError::PoolExhausted));

    // Dropping m1 returns the slot so a fresh run succeeds immediately.
    drop(m1);
    verify_slot_reusable(&sandbox);
}

#[test]
fn host_mount_closes_uncommitted_on_trap_and_cancel_preserves_stdout() {
    let sandbox = test_engine(EpochTicker::manual());

    // Guest opens a file on host mount /data (preopen fd 3), writes "hello" to stdout, then loops.
    let open_and_loop_wat = r#"
    (module
      (import "wasi_snapshot_preview1" "path_open"
        (func $open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write"
        (func $write (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 16) "out.txt")
      (data (i32.const 32) "hello")
      (func (export "_start")
        ;; path_open(fd=3, dirflags=0, path=16, len=7, oflags=1(creat), rights_base=all, rights_inh=0, fdflags=0, out_fd=64)
        (drop (call $open (i32.const 3) (i32.const 0) (i32.const 16) (i32.const 7) (i32.const 1)
          (i64.const 268435455) (i64.const 0) (i32.const 0) (i32.const 64)))
        ;; fd_write(1, iov@80=[32, 5], 1, nwritten@96)
        (i32.store (i32.const 80) (i32.const 32))
        (i32.store (i32.const 84) (i32.const 5))
        (drop (call $write (i32.const 1) (i32.const 80) (i32.const 1) (i32.const 96)))
        ;; infinite loop until cancelled
        (loop $spin (br $spin))
      )
    )"#;
    let wasm = wat::parse_str(open_and_loop_wat).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, false).unwrap();

    let mut machine = sandbox
        .start_step_machine(
            pre,
            RunConfig {
                entrypoint: Entrypoint::Command,
                fuel_slice: 1_000,
                mounts: vec![MountSpec::new(
                    "/data".to_string(),
                    true,
                    MountBackend::Host { mount_id: 7 },
                )],
                ..RunConfig::default()
            },
        )
        .unwrap();

    let cancel = machine.cancel_handle();
    let mut reply: Option<HostReply> = None;
    let mut close_commits = Vec::new();
    let mut saw_open = false;
    let mut saw_yield_after_open = false;

    let out = loop {
        match machine.step(reply.take()).unwrap() {
            Step::NeedsHost {
                seq,
                request: HostRequest::Fs(fs_req),
                fuel_used,
                ..
            } => match fs_req {
                FsRequest::Open { .. } => {
                    saw_open = true;
                    assert!(
                        fuel_used > 0,
                        "NeedsHost must report exact non-zero fuel_used"
                    );
                    let mut stat = FileStat::new(FileType::RegularFile, 99, 0, 0);
                    stat.dev = 0;
                    reply = Some(HostReply::Fs {
                        seq,
                        result: Ok(FsReply::Opened(OpenedHandle::new(42, stat))),
                    });
                }
                FsRequest::Close { handle, commit, .. } => {
                    assert_eq!(handle, 42);
                    close_commits.push(commit);
                    reply = Some(HostReply::Fs {
                        seq,
                        result: Ok(FsReply::Unit),
                    });
                }
                _ => {
                    reply = Some(HostReply::Fs {
                        seq,
                        result: Err(FsError::errno(wasiverse_core::wasi_p1::Errno::NoSys)),
                    });
                }
            },
            Step::NeedsHost { seq, .. } => {
                reply = Some(HostReply::Slept { seq });
            }
            Step::Yielded { .. } => {
                if saw_open && !saw_yield_after_open {
                    saw_yield_after_open = true;
                    cancel.cancel();
                }
            }
            Step::Done(out) => break out,
        }
    };

    assert!(saw_open, "guest must open host handle before cancellation");
    assert_eq!(out.termination, Termination::Cancelled);
    assert_eq!(
        out.stdout, b"hello",
        "stdout written before cancel must be preserved"
    );
    assert_eq!(
        close_commits,
        vec![false],
        "open host handle must be closed with commit = false on cancellation"
    );
    verify_slot_reusable(&sandbox);
}

/// Run a program that reads the folder of its preopen on a mount the caller serves, so the
/// mount opens a handle for it, and then ends by `ending`. Returns how the run ended, each
/// handle the mount opened, and each close it was sent, with its commit.
fn preopen_handle_across_an_ending(ending: &str) -> (Termination, Vec<u64>, Vec<(u64, bool)>) {
    let sandbox = test_engine(EpochTicker::manual());
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "fd_readdir"
        (func $readdir (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $close (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (drop (call $readdir (i32.const 3) (i32.const 1024) (i32.const 256) (i64.const 0)
          (i32.const 16)))
        {ending}))"#
    );
    let wasm = wat::parse_str(&wat).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, false).unwrap();
    let mut machine = sandbox
        .start_step_machine(
            pre,
            RunConfig {
                entrypoint: Entrypoint::Command,
                fuel_slice: 1_000,
                mounts: vec![MountSpec::new(
                    "/data".to_string(),
                    false,
                    MountBackend::Host { mount_id: 7 },
                )],
                ..RunConfig::default()
            },
        )
        .unwrap();
    let cancel = machine.cancel_handle();
    let mut reply: Option<HostReply> = None;
    let mut served = ServedFolder::default();
    let out = loop {
        match machine.step(reply.take()).unwrap() {
            Step::NeedsHost { seq, request, .. } => reply = Some(served.answer(seq, request)),
            Step::Yielded { .. } => {
                if !served.opened.is_empty() {
                    cancel.cancel();
                }
            }
            Step::Done(out) => break out,
        }
    };
    verify_slot_reusable(&sandbox);
    (out.termination, served.opened, served.closed)
}

/// A caller serving an empty folder that notes each handle it opens and each close it is sent,
/// with its commit.
#[derive(Default)]
struct ServedFolder {
    opened: Vec<u64>,
    closed: Vec<(u64, bool)>,
}

impl ServedFolder {
    fn answer(&mut self, seq: u64, request: HostRequest) -> HostReply {
        let HostRequest::Fs(fs_req) = request else {
            return HostReply::Slept { seq };
        };
        let result = match fs_req {
            FsRequest::Open { .. } => {
                let handle = 100 + self.opened.len() as u64;
                self.opened.push(handle);
                let mut stat = FileStat::new(FileType::Directory, 1, 0, 0);
                stat.dev = 0;
                Ok(FsReply::Opened(OpenedHandle::new(handle, stat)))
            }
            FsRequest::ReaddirPage { .. } => Ok(FsReply::DirPage(DirPage::new(Vec::new(), None))),
            FsRequest::Close { handle, commit, .. } => {
                self.closed.push((handle, commit));
                Ok(FsReply::Unit)
            }
            _ => Err(FsError::errno(wasiverse_core::wasi_p1::Errno::NoSys)),
        };
        HostReply::Fs { seq, result }
    }
}

/// Open a session whose turn reads the folder of its preopen on a mount the caller serves, run
/// one turn, and close the session with `shutdown_timeout`. `shutdown` is the program's own
/// shutdown export, if it has one. Returns each handle the mount opened and each close it was
/// sent.
fn preopen_handle_across_a_sessions_close(
    turn_ending: &str,
    shutdown: &str,
    shutdown_timeout: Duration,
) -> (Vec<u64>, Vec<(u64, bool)>) {
    let served = std::cell::RefCell::new(ServedFolder::default());
    let mut sess = served_folder_session(turn_ending, shutdown, shutdown_timeout, &served);
    let _ = sess.run_turn(
        TurnConfig {
            code: b"a".to_vec(),
            fuel_slice: 10_000,
            ..TurnConfig::default()
        },
        |seq, req| served.borrow_mut().answer(seq, req),
    );
    sess.close_with_handler(&mut |seq, req| served.borrow_mut().answer(seq, req));
    drop(sess);
    let served = served.into_inner();
    (served.opened, served.closed)
}

/// A session whose turn reads the folder of its preopen on a mount `served` answers, then ends
/// with `turn_ending`. `shutdown` is the program's own shutdown export, if it has one.
fn served_folder_session(
    turn_ending: &str,
    shutdown: &str,
    shutdown_timeout: Duration,
    served: &std::cell::RefCell<ServedFolder>,
) -> wasiverse_core::session::SessionMachine {
    let sandbox = test_engine(EpochTicker::manual());
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "fd_readdir"
        (func $readdir (param i32 i32 i32 i64 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
      (func (export "turn") (param i32 i32) (result i32)
        (drop (call $readdir (i32.const 3) (i32.const 2048) (i32.const 256) (i64.const 0)
          (i32.const 16)))
        {turn_ending}
        (i32.const 0))
      {shutdown})"#
    );
    let wasm = wat::parse_str(&wat).unwrap();
    let (m, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&m, false).unwrap();
    sandbox
        .open_session(
            pre,
            SessionConfig {
                mounts: vec![MountSpec::new(
                    "/data".to_string(),
                    false,
                    MountBackend::Host { mount_id: 7 },
                )],
                shutdown_timeout,
                ..SessionConfig::default()
            },
            |seq, req| served.borrow_mut().answer(seq, req),
        )
        .unwrap()
}

#[test]
fn a_session_its_timer_ends_or_that_is_dropped_sends_no_close_to_a_served_mount() {
    // The timer's thread and a drop run none of the caller's code, so a handle the program
    // still holds on a served mount is dropped with the session, and no close is sent for it.
    for ending in ["timer", "drop"] {
        let served = std::cell::RefCell::new(ServedFolder::default());
        let mut sess = served_folder_session("", "", Duration::from_secs(5), &served);
        sess.run_turn(
            TurnConfig {
                code: b"a".to_vec(),
                fuel_slice: 10_000,
                ..TurnConfig::default()
            },
            |seq, req| served.borrow_mut().answer(seq, req),
        )
        .unwrap();
        if ending == "timer" {
            let later = std::time::Instant::now() + Duration::from_secs(1 << 20);
            let Expired::Ended(released) = sess.expire_if_due(later) else {
                panic!("the session was not due");
            };
            drop(released);
            assert_eq!(sess.ended(), Some(&SessionEnd::Idle));
        }
        drop(sess);
        let served = served.into_inner();
        assert_eq!(served.opened, vec![100], "{ending}");
        assert_eq!(served.closed, vec![], "{ending}");
    }
}

#[test]
fn a_close_that_lands_as_a_turn_finishes_closes_a_served_preopens_handle() {
    // The program runs to its end, or quits, and only then, before the session takes the turn
    // back, is a close asked for. The program met no stop, so its shutdown runs as after a
    // close that came once the turn was back, and the caller that takes the turn back runs it
    // and closes the handle, once.
    let shutdown = r#"(func (export "shutdown") (result i32) (i32.const 0))"#;
    for (turn_ending, ended) in [("", "closed"), ("(return (i32.const 263))", "quit")] {
        let served = std::cell::RefCell::new(ServedFolder::default());
        let mut sess =
            served_folder_session(turn_ending, shutdown, Duration::from_secs(5), &served);
        let mut stepper = sess
            .start_turn_step(TurnConfig {
                code: b"a".to_vec(),
                fuel_slice: 10_000,
                ..TurnConfig::default()
            })
            .unwrap();
        let mut reply = None;
        let finished = loop {
            match stepper.step(reply.take()).unwrap() {
                TurnStep::Done(finished) => break finished,
                TurnStep::NeedsHost { seq, request, .. } => {
                    reply = Some(served.borrow_mut().answer(seq, request));
                }
                TurnStep::Yielded => {}
            }
        };
        drop(stepper);
        assert!(matches!(sess.begin_close(), Closing::Recorded));
        let closing = sess.return_turn(finished).1;
        assert_eq!(served.borrow().closed, vec![], "{turn_ending:?}");
        if let Some(work) = closing {
            let done = work.run(&mut |seq, req| served.borrow_mut().answer(seq, req));
            sess.end_shutdown(done);
        }
        assert_eq!(
            sess.ended().map(SessionEnd::as_str),
            Some(ended),
            "{turn_ending:?}"
        );
        assert_eq!(
            sess.shutdown_outcome(),
            Some(&ShutdownOutcome::Clean),
            "{turn_ending:?}"
        );
        drop(sess);
        let served = served.into_inner();
        assert_eq!(served.opened, vec![100], "{turn_ending:?}");
        assert_eq!(served.closed, vec![(100, false)], "{turn_ending:?}");
    }
}

#[test]
fn a_served_preopens_folder_handle_is_closed_once_when_a_session_ends() {
    let shutdown = r#"(func (export "shutdown") (result i32) (i32.const 0))"#;
    let cases = [
        ("", shutdown, Duration::from_secs(5)),
        ("", "", Duration::from_secs(5)),
        ("", shutdown, Duration::ZERO),
        ("unreachable", shutdown, Duration::from_secs(5)),
    ];
    for (turn_ending, shutdown, timeout) in cases {
        let (opened, closed) =
            preopen_handle_across_a_sessions_close(turn_ending, shutdown, timeout);
        let case = format!("{turn_ending:?} {shutdown:?} {timeout:?}");
        assert_eq!(opened, vec![100], "{case}");
        assert_eq!(closed, vec![(100, false)], "{case}");
    }
}

#[test]
fn a_served_preopens_folder_handle_is_closed_once_on_every_ending() {
    let endings = [
        ("(call $exit (i32.const 0))", Termination::Exited(0)),
        ("", Termination::Exited(0)),
        ("(call $exit (i32.const 3))", Termination::Exited(3)),
        ("unreachable", Termination::Trap(String::new())),
        ("(loop $spin (br $spin))", Termination::Cancelled),
        (
            "(drop (call $close (i32.const 3))) (call $exit (i32.const 0))",
            Termination::Exited(0),
        ),
    ];
    for (ending, want) in endings {
        let (termination, opened, closed) = preopen_handle_across_an_ending(ending);
        assert_eq!(
            std::mem::discriminant(&termination),
            std::mem::discriminant(&want),
            "{ending}: {termination:?}"
        );
        assert_eq!(opened, vec![100], "{ending}");
        // A folder's handle holds no writes, so it is closed without committing any.
        assert_eq!(closed, vec![(100, false)], "{ending}");
    }
}

#[test]
fn wasm_start_section_detector_is_exact_and_fail_closed() {
    let no_start = wat::parse_str(
        r#"(module (memory (export "memory") 1) (data (i32.const 0) "abc") (func (export "_start")))"#,
    )
    .unwrap();
    let with_start =
        wat::parse_str(r#"(module (func $s) (start $s) (func (export "_start")))"#).unwrap();
    assert!(!wasiverse_core::imports::wasm_has_start_section(&no_start));
    assert!(wasiverse_core::imports::wasm_has_start_section(&with_start));
    // Malformed / truncated binaries fail closed (true).
    assert!(wasiverse_core::imports::wasm_has_start_section(b"notwasm"));
    assert!(wasiverse_core::imports::wasm_has_start_section(
        &no_start[..no_start.len() - 1]
    ));
}

#[test]
fn grant_judge_refuses_parent_above_active_snapshot_and_default_cache() {
    let tmp = TempDir::new().unwrap();
    let parent_dir = tmp.path().join("workspace");
    let snap_dir = parent_dir.join("snaps");
    std::fs::create_dir_all(&snap_dir).unwrap();

    // Register active snapshot dir inside parent_dir; writable grant on parent_dir MUST be refused.
    let _snap_guard = check_snapshot_dir_against_writable_grants(&snap_dir).unwrap();
    let grant_above = HostGrant {
        host_path: parent_dir.clone(),
        guest_path: "/work".to_string(),
        writable: true,
    };
    let ctx = GrantJudgeContext::default();
    assert!(matches!(
        judge_host_grants(std::slice::from_ref(&grant_above), &ctx),
        Err(CoreError::InvalidGrant(_))
    ));

    // When explicit_cache_dir is None, granting the user's default cache directory must still be refused.
    if let Some(default_cache) = wasiverse_core::platform::default_cache_dir()
        && let Some(existing_parent) = default_cache.ancestors().find(|p| p.is_dir())
    {
        let grant_default = HostGrant {
            host_path: existing_parent.to_path_buf(),
            guest_path: "/cache_parent".to_string(),
            writable: true,
        };
        assert!(matches!(
            judge_host_grants(std::slice::from_ref(&grant_default), &ctx),
            Err(CoreError::InvalidGrant(_))
        ));
    }
}

#[test]
fn session_handles_void_shutdown_null_host_alloc_and_trapped_quit_shutdown() {
    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();

    // Reactor with `shutdown: () -> ()` (void) that traps on shutdown, `host_alloc` returning 0
    // (must NOT overwrite address 0), and `turn` returning 256 + 7 (quit with exit code 7).
    let reactor_wat = r#"
    (module
      (memory (export "memory") 1)
      (data (i32.const 0) "\aa\bb\cc\dd")
      (func (export "host_alloc") (param i32) (result i32)
        (i32.const 0))
      (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
        ;; Verify address 0 was NOT overwritten when host_alloc returned 0
        (if (i32.ne (i32.load (i32.const 0)) (i32.const 0xddccbbaa))
          (then (unreachable)))
        (i32.const 263))
      (func (export "shutdown")
        (unreachable))
    )"#;
    let wasm = wat::parse_str(reactor_wat).unwrap();
    let (module, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&module, false).unwrap();

    // Must open cleanly without panicking on `shutdown: () -> ()`.
    let mut sess = sandbox
        .open_session(pre, SessionConfig::default(), |seq, _| HostReply::Slept {
            seq,
        })
        .expect("open session with void shutdown");

    let out = sess
        .run_turn(
            TurnConfig {
                code: b"print(1)".to_vec(),
                stdin: Vec::new(),
                max_fuel: None,
                fuel_slice: 10_000,
                deadline: None,
                output: OutputConfig::default(),
                ..TurnConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .expect("run quit turn");
    assert_eq!(out.termination, Termination::Exited(7));
    assert!(out.ended_session);
    assert_eq!(sess.ended(), Some(&SessionEnd::Quit));
    assert!(matches!(
        sess.shutdown_outcome(),
        Some(ShutdownOutcome::Trapped(_))
    ));
}

#[test]
fn limiter_caps_cumulative_multi_memory_and_table_allocations() {
    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();

    // Two 10 MiB memories (160 pages each = 20 MiB total) under a 16 MiB cap MUST fail.
    let multi_mem_wat = r#"
    (module
      (memory (export "memory") 160)
      (memory 160)
      (func (export "_start"))
    )"#;
    let out = sandbox
        .run_wasm(
            &wat::parse_str(multi_mem_wat).unwrap(),
            RunConfig {
                entrypoint: Entrypoint::Command,
                max_memory_bytes: Some(16 * 1024 * 1024),
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(out.termination, Termination::MemoryLimitExceeded);

    // A table of 16,384 funcrefs (128 KiB at 8 bytes/element) under a 64 KiB cap MUST fail.
    let big_table_wat = r#"
    (module
      (table 16384 funcref)
      (func (export "_start"))
    )"#;
    let out_tbl = sandbox
        .run_wasm(
            &wat::parse_str(big_table_wat).unwrap(),
            RunConfig {
                entrypoint: Entrypoint::Command,
                max_memory_bytes: Some(64 * 1024),
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(out_tbl.termination, Termination::MemoryLimitExceeded);
}

#[test]
fn fuel_limit_enforced_in_wasm_start_host_alloc_turn_input_and_prepare() {
    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();

    // 1. Wasm `start` function burning a finite 25,000-iteration loop MUST hit OutOfFuel under
    // max_fuel=500 (a finite loop ensures removing the fix exits 0 and fails loudly rather than
    // hanging on SETUP_FUEL_BUDGET).
    let start_loop_wat = r#"
    (module
      (memory (export "memory") 1)
      (func $init
        (local $i i32)
        (loop $l
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br_if $l (i32.lt_u (local.get $i) (i32.const 25000)))))
      (start $init)
      (func (export "_start"))
    )"#;
    let out_start = sandbox
        .run_wasm(
            &wat::parse_str(start_loop_wat).unwrap(),
            RunConfig {
                entrypoint: Entrypoint::Command,
                max_fuel: Some(500),
                fuel_slice: 100,
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(out_start.termination, Termination::OutOfFuel);

    // 2. Session `host_alloc` burning infinite loop MUST hit OutOfFuel and end session.
    let alloc_loop_wat = r#"
    (module
      (memory (export "memory") 1)
      (func (export "host_alloc") (param i32) (result i32)
        (loop $l (br $l))
        (i32.const 1024))
      (func (export "turn") (param i32 i32) (result i32)
        (i32.const 0))
    )"#;
    let wasm_alloc = wat::parse_str(alloc_loop_wat).unwrap();
    let (m_alloc, _) = sandbox.load_or_compile_wasm(&wasm_alloc, None).unwrap();
    let pre_alloc = sandbox.prepare_module(&m_alloc, false).unwrap();
    let mut sess_alloc = sandbox
        .open_session(pre_alloc, SessionConfig::default(), |seq, _| {
            HostReply::Slept { seq }
        })
        .unwrap();
    let out_alloc = sess_alloc
        .run_turn(
            TurnConfig {
                code: b"x".to_vec(),
                stdin: Vec::new(),
                max_fuel: Some(500),
                fuel_slice: 100,
                deadline: None,
                output: OutputConfig::default(),
                ..TurnConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(out_alloc.termination, Termination::OutOfFuel);
    assert!(out_alloc.ended_session);

    // 3. Session `turn_input` trapping MUST end session with Trap (never exit 0).
    let turn_input_trap_wat = r#"
    (module
      (memory (export "memory") 1)
      (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
      (func (export "turn_input") (param i32 i32) (result i32)
        (unreachable))
      (func (export "turn") (param i32 i32) (result i32)
        (i32.const 0))
    )"#;
    let wasm_ti = wat::parse_str(turn_input_trap_wat).unwrap();
    let (m_ti, _) = sandbox.load_or_compile_wasm(&wasm_ti, None).unwrap();
    let pre_ti = sandbox.prepare_module(&m_ti, false).unwrap();
    let mut sess_ti = sandbox
        .open_session(pre_ti, SessionConfig::default(), |seq, _| {
            HostReply::Slept { seq }
        })
        .unwrap();
    let out_ti = sess_ti
        .run_turn(
            TurnConfig {
                code: b"x".to_vec(),
                stdin: b"hi".to_vec(),
                max_fuel: Some(10_000),
                fuel_slice: 1_000,
                deadline: None,
                output: OutputConfig::default(),
                ..TurnConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert!(matches!(out_ti.termination, Termination::Trap(_)));
    assert!(out_ti.ended_session);

    // 4. `prepare_snapshot` with looping `host_alloc` MUST fail with out of fuel.
    let prep_loop_wat = r#"
    (module
      (memory (export "memory") 1)
      (func (export "host_alloc") (param i32) (result i32)
        (loop $l (br $l))
        (i32.const 1024))
      (func (export "prepare") (param i32 i32) (result i32)
        (i32.const 0))
    )"#;
    let wasm_prep = wat::parse_str(prep_loop_wat).unwrap();
    let (m_prep, _) = sandbox.load_or_compile_wasm(&wasm_prep, None).unwrap();
    let pre_prep = sandbox.prepare_module(&m_prep, false).unwrap();
    let err = sandbox
        .prepare_snapshot(
            pre_prep,
            SessionConfig {
                default_fuel_limit: Some(500),
                fuel_slice: 100,
                ..SessionConfig::default()
            },
            "import math",
            SnapshotProvenance {
                program: "python".to_string(),
                binary_sha256: "00".repeat(32),
                library_sha256: "11".repeat(32),
                home: "/tmp".to_string(),
                sandbox_paths: Vec::new(),
                env_names: Vec::new(),
                made_at: "2026-12-14T00:00:00Z".to_string(),
                ..SnapshotProvenance::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap_err();
    assert!(matches!(
        err,
        CoreError::SnapshotFailed { ref reason, .. } if reason == "out of fuel"
    ));
}

#[test]
fn session_checkpoint_rearms_deadline_preserves_session_on_missing_export_and_clears_idle_cancel() {
    let ticker = EpochTicker::manual();
    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        ticker.clone(),
    )
    .unwrap();

    // 1. Reactor WITH checkpoint export: run turn, advance ticker past previous turn's deadline,
    // trigger idle cancel, then verify BOTH checkpoint() AND subsequent turn succeed cleanly.
    let ckpt_wat = r#"
    (module
      (memory (export "memory") 1)
      (global $state (mut i32) (i32.const 0))
      (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
      (func (export "turn") (param i32 i32) (result i32)
        (local $i i32)
        (loop $l
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br_if $l (i32.lt_u (local.get $i) (i32.const 500))))
        (i32.store (i32.const 0) (i32.add (i32.load (i32.const 0)) (i32.const 1)))
        (i32.const 0))
      (func (export "checkpoint") (param $enter i32) (result i32)
        (global.set $state (local.get $enter))
        (i32.const 0))
    )"#;
    let wasm = wat::parse_str(ckpt_wat).unwrap();
    let (m, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&m, false).unwrap();
    let mut sess = sandbox
        .open_session(
            pre,
            SessionConfig {
                default_deadline: Some(Duration::from_millis(50)),
                ..SessionConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();

    let t1 = sess
        .run_turn(
            TurnConfig {
                code: b"a".to_vec(),
                stdin: Vec::new(),
                max_fuel: None,
                fuel_slice: 10_000,
                deadline: Some(Duration::from_millis(50)),
                output: OutputConfig::default(),
                ..TurnConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(t1.termination, Termination::Exited(0));

    // Advance clock well past turn 1's deadline AND trip cancel while idle.
    ticker.advance(500);
    sess.cancel_handle().cancel();

    let snap = sess
        .checkpoint(SnapshotProvenance {
            program: "python".to_string(),
            binary_sha256: "00".repeat(32),
            library_sha256: "11".repeat(32),
            home: "/tmp".to_string(),
            sandbox_paths: Vec::new(),
            env_names: Vec::new(),
            parent_memory_sha256: None,
            made_at: "2026-12-14T00:00:00Z".to_string(),
        })
        .expect("checkpoint must succeed after idle epoch advance and stale cancel");
    assert_eq!(snap.origin().made_from, "session");
    assert!(sess.is_open());

    // Another idle cancel must NOT poison the next turn; advance the manual epoch mid-turn so
    // Wasmtime's epoch callback actually runs and checks `self.cancelled`.
    sess.cancel_handle().cancel();
    let mut tm = sess
        .start_turn_step(TurnConfig {
            code: b"b".to_vec(),
            stdin: Vec::new(),
            max_fuel: None,
            fuel_slice: 100,
            deadline: Some(Duration::from_millis(500)),
            output: OutputConfig::default(),
            ..TurnConfig::default()
        })
        .unwrap();
    let mut ticked = false;
    let fin = loop {
        match tm.step(None).unwrap() {
            wasiverse_core::session::TurnStep::Yielded => {
                if !ticked {
                    ticker.advance(1);
                    ticked = true;
                }
            }
            wasiverse_core::session::TurnStep::NeedsHost { seq, .. } => {
                let _ = tm.step(Some(HostReply::Slept { seq })).unwrap();
            }
            wasiverse_core::session::TurnStep::Done(f) => break f,
        }
    };
    assert!(
        ticked,
        "turn 2 must yield so an epoch tick fires during guest execution"
    );
    let t2 = sess.finish_turn_step(fin);
    assert_eq!(t2.termination, Termination::Exited(0));

    // 2. Reactor WITHOUT checkpoint export: checkpoint() must return MissingExport while keeping
    // the session open and usable for further turns.
    let no_ckpt_wat = r#"
    (module
      (memory (export "memory") 1)
      (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
      (func (export "turn") (param i32 i32) (result i32) (i32.const 0))
    )"#;
    let wasm2 = wat::parse_str(no_ckpt_wat).unwrap();
    let (m2, _) = sandbox.load_or_compile_wasm(&wasm2, None).unwrap();
    let pre2 = sandbox.prepare_module(&m2, false).unwrap();
    let mut sess2 = sandbox
        .open_session(pre2, SessionConfig::default(), |seq, _| HostReply::Slept {
            seq,
        })
        .unwrap();
    let err = sess2
        .checkpoint(SnapshotProvenance {
            program: "python".to_string(),
            binary_sha256: "00".repeat(32),
            library_sha256: "11".repeat(32),
            home: "/tmp".to_string(),
            sandbox_paths: Vec::new(),
            env_names: Vec::new(),
            parent_memory_sha256: None,
            made_at: "2026-12-14T00:00:00Z".to_string(),
        })
        .unwrap_err();
    assert!(matches!(err, CoreError::MissingExport(ref name) if name == "checkpoint"));
    assert!(sess2.is_open());
    let t_after = sess2
        .run_turn(
            TurnConfig {
                code: b"ok".to_vec(),
                stdin: Vec::new(),
                max_fuel: None,
                fuel_slice: 10_000,
                deadline: None,
                output: OutputConfig::default(),
                ..TurnConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(t_after.termination, Termination::Exited(0));
}

#[test]
fn dropping_sandbox_engine_keeps_epoch_ticker_alive_for_live_step_machine() {
    let ticker = EpochTicker::manual();
    let spin_wat = r#"
    (module
      (func (export "_start")
        (loop $l (br $l)))
    )"#;
    let mut machine = {
        let sandbox = SandboxEngine::with_ticker(
            PoolConfig::on_demand(),
            CacheConfig {
                dir: None,
                ..CacheConfig::default()
            },
            ticker.clone(),
        )
        .unwrap();
        let pre = sandbox
            .prepare_arbitrary_wasm(&wat::parse_str(spin_wat).unwrap(), false, None)
            .unwrap();
        sandbox
            .start_step_machine(
                pre,
                RunConfig {
                    entrypoint: Entrypoint::Command,
                    deadline: Some(Duration::from_millis(50)),
                    fuel_slice: 500,
                    ..RunConfig::default()
                },
            )
            .unwrap()
    };
    // SandboxEngine is dropped, yet StepMachine holds TickerRegistration so ticker still ticks it!
    assert_eq!(ticker.registered_count(), 1);
    assert!(matches!(machine.step(None).unwrap(), Step::Yielded { .. }));
    ticker.advance(20);
    let out = loop {
        match machine.step(None).unwrap() {
            Step::Done(o) => break o,
            Step::Yielded { .. } => {
                ticker.advance(5);
            }
            Step::NeedsHost { seq, .. } => {
                let _ = machine.step(Some(HostReply::Slept { seq })).unwrap();
            }
        }
    };
    assert_eq!(out.termination, Termination::Deadline);
    drop(machine);
    assert_eq!(ticker.registered_count(), 0);
}

#[test]
fn grant_judge_refuses_nested_ro_inside_rw_and_snapshot_load_rejects_oversize_before_decompress() {
    let tmp = TempDir::new().unwrap();
    let parent = tmp.path().join("rw_parent");
    let child = parent.join("ro_child");
    std::fs::create_dir_all(&child).unwrap();

    let grants = vec![
        HostGrant {
            host_path: parent,
            guest_path: "/work".to_string(),
            writable: true,
        },
        HostGrant {
            host_path: child,
            guest_path: "/secrets".to_string(),
            writable: false,
        },
    ];
    assert!(matches!(
        judge_host_grants(&grants, &GrantJudgeContext::default()),
        Err(CoreError::InvalidGrant(_))
    ));

    // System cache dir must be covered in all_computable_cache_dirs.
    let all_caches = wasiverse_core::platform::all_computable_cache_dirs(None);
    let sys_dir = wasiverse_core::platform::default_system_cache_dir();
    assert!(all_caches.contains(&sys_dir));

    // Snapshot::load_with_max_bytes must refuse oversized declared memory_bytes before decompressing.
    let snap_path = tmp.path().join("big.snap");
    let raw_image = vec![0u8; 65536 * 4]; // 256 KiB of zeros (compresses to ~300 bytes)
    let origin = wasiverse_core::snapshot::SnapshotProvenance {
        program: "python".to_string(),
        binary_sha256: "00".repeat(32),
        library_sha256: "11".repeat(32),
        home: "/tmp".to_string(),
        made_at: "2026-12-14T00:00:00Z".to_string(),
        ..Default::default()
    }
    .prelude_origin(&raw_image, "", None);
    let snap = wasiverse_core::snapshot::Snapshot::from_raw(raw_image, origin).unwrap();
    snap.save(&snap_path).unwrap();
    let err = wasiverse_core::snapshot::Snapshot::load_with_max_bytes(&snap_path, Some(65536))
        .unwrap_err();
    assert!(matches!(err, CoreError::SnapshotTooLarge(_)));
}

#[test]
fn sleep_bounded_enforces_deadline_even_when_poll_oneoff_is_last_instruction() {
    let sandbox = SandboxEngine::new(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
    )
    .unwrap();

    // Guest sleeps 10 seconds via poll_oneoff and immediately returns (no loop afterward).
    let sleep_wat = r#"
    (module
      (import "wasi_snapshot_preview1" "poll_oneoff"
        (func $poll (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        ;; subscription at offset 0 (48 bytes):
        ;; userdata=1, tag=0(CLOCK), clock_id=1(MONOTONIC), timeout=10_000_000_000ns, precision=0, flags=0
        (i64.store (i32.const 0) (i64.const 1))
        (i32.store8 (i32.const 8) (i32.const 0))
        (i32.store (i32.const 16) (i32.const 1))
        (i64.store (i32.const 24) (i64.const 10000000000))
        (i64.store (i32.const 32) (i64.const 0))
        (i32.store16 (i32.const 40) (i32.const 0))
        (drop (call $poll (i32.const 0) (i32.const 64) (i32.const 1) (i32.const 128)))
      )
    )"#;
    let pre = sandbox
        .prepare_arbitrary_wasm(&wat::parse_str(sleep_wat).unwrap(), false, None)
        .unwrap();
    let deadline = Duration::from_millis(80);
    let mut machine = sandbox
        .start_step_machine(
            pre,
            RunConfig {
                entrypoint: Entrypoint::Command,
                deadline: Some(deadline),
                ..RunConfig::default()
            },
        )
        .unwrap();
    let deadline_at = Some(std::time::Instant::now() + deadline + Duration::from_millis(2));
    let cancel = machine.cancel_handle();
    let mut reply: Option<HostReply> = None;
    let mut sleep_yields = 0u32;
    let mut max_yielded_ns = 0u64;
    let out = loop {
        match machine.step(reply.take()).unwrap() {
            Step::NeedsHost {
                seq,
                request: HostRequest::Sleep { duration_ns },
                ..
            } => {
                sleep_yields += 1;
                max_yielded_ns = max_yielded_ns.max(duration_ns);
                wasiverse_core::step::sleep_bounded(duration_ns, deadline_at, &cancel);
                reply = Some(HostReply::Slept { seq });
            }
            Step::NeedsHost { seq, .. } => {
                reply = Some(HostReply::Slept { seq });
            }
            Step::Yielded { .. } => {}
            Step::Done(o) => break o,
        }
    };
    assert_eq!(out.termination, Termination::Deadline);
    assert_eq!(sleep_yields, 1, "expected exactly one Sleep host yield");
    assert!(
        max_yielded_ns <= 100_000_000,
        "core must clamp 10s guest sleep to <= deadline + margin (100ms), got {max_yielded_ns}ns"
    );
}

#[test]
fn walk_host_path_tracks_root_identity_and_pops_parent_dir_for_overlap() {
    #[cfg(feature = "test-switches")]
    use wasiverse_core::grants::check_test_catalog_cache_dir;
    use wasiverse_core::grants::paths_overlap;
    use wasiverse_core::platform::{default_cache_dir, walk_host_path};

    let tmp = TempDir::new().unwrap();
    let sub = tmp.path().join("sub");
    std::fs::create_dir_all(&sub).unwrap();

    // Walking the filesystem root must yield a non-empty identity chain (never panic or fail open).
    let root_path = tmp
        .path()
        .ancestors()
        .last()
        .expect("temp dir must have a filesystem root");
    let walked_root = walk_host_path(root_path, false, false).unwrap();
    assert!(
        !walked_root.chain.is_empty(),
        "root path {} must carry its OS identity",
        root_path.display()
    );
    #[cfg(feature = "test-switches")]
    assert!(
        check_test_catalog_cache_dir(root_path).is_err(),
        "filesystem root overlaps every protected cache and must be refused"
    );

    // ParentDir (`..`) through an existing sibling into a missing target must pop `sub` from
    // `chain` so `paths_overlap` detects overlap against `tmp/missing_target`.
    let direct_missing = tmp.path().join("missing_cache").join("leaf");
    let dotdot_missing = sub.join("..").join("missing_cache").join("leaf");
    let walked_direct = walk_host_path(&direct_missing, true, true).unwrap();
    let walked_dotdot = walk_host_path(&dotdot_missing, true, true).unwrap();
    assert_eq!(walked_dotdot.chain, walked_direct.chain);
    assert_eq!(walked_dotdot.missing, walked_direct.missing);
    assert!(paths_overlap(&walked_dotdot, &walked_direct));

    // ParentDir traversal into the platform default cache must also be refused.
    if let Some(def_cache) = default_cache_dir()
        && let Some(parent) = def_cache.parent()
    {
        let sibling = parent.join("tmp_sibling_probe");
        let _ = std::fs::create_dir_all(&sibling);
        if sibling.is_dir()
            && let Some(leaf) = def_cache.file_name()
        {
            let via_dotdot = sibling.join("..").join(leaf);
            #[cfg(feature = "test-switches")]
            assert!(
                check_test_catalog_cache_dir(&via_dotdot).is_err(),
                "a test catalog's cache reached through '..' ({}) must be refused",
                via_dotdot.display()
            );
            let walked = walk_host_path(&via_dotdot, true, true).unwrap();
            let walked_default = walk_host_path(&def_cache, true, true).unwrap();
            assert!(paths_overlap(&walked, &walked_default));
            let _ = std::fs::remove_dir(&sibling);
        }
    }
}

#[test]
fn session_shutdown_is_bounded_by_guest_fuel() {
    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();

    // Finite 50,000-iteration shutdown loop MUST trap OutOfFuel under default_fuel_limit=1000
    // (a finite loop guarantees that running on SETUP_FUEL_BUDGET would finish Clean and fail).
    let wat = r#"
    (module
      (memory (export "memory") 1)
      (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
      (func (export "turn") (param i32 i32) (result i32) (i32.const 0))
      (func (export "shutdown") (result i32)
        (local $i i32)
        (loop $l
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br_if $l (i32.lt_u (local.get $i) (i32.const 50000))))
        (i32.const 0))
    )"#;
    let wasm = wat::parse_str(wat).unwrap();
    let (m, _) = sandbox.load_or_compile_wasm(&wasm, None).unwrap();
    let pre = sandbox.prepare_module(&m, false).unwrap();
    let mut sess = sandbox
        .open_session(
            pre,
            SessionConfig {
                default_fuel_limit: Some(1_000),
                fuel_slice: 200,
                shutdown_timeout: Duration::from_secs(5),
                ..SessionConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    sess.close();
    assert!(
        matches!(sess.shutdown_outcome(), Some(ShutdownOutcome::Trapped(_))),
        "hostile shutdown loop must trap on guest fuel limit, got {:?}",
        sess.shutdown_outcome()
    );
}

#[test]
fn cached_start_function_module_cannot_bypass_fuel_via_swapped_disk_path() {
    let tmp = TempDir::new().unwrap();
    let cache_dir = tmp.path().join("cache");
    let start_wasm = wat::parse_str(
        r#"(module
          (memory (export "memory") 1)
          (func $init
            (local $i i32)
            (loop $l
              (local.set $i (i32.add (local.get $i) (i32.const 1)))
              (br_if $l (i32.lt_u (local.get $i) (i32.const 25000)))))
          (start $init)
          (func (export "_start")))"#,
    )
    .unwrap();
    let benign_wasm =
        wat::parse_str(r#"(module (memory (export "memory") 1) (func (export "_start")))"#)
            .unwrap();
    let wasm_path = tmp.path().join("guest.wasm");
    std::fs::write(&wasm_path, &start_wasm).unwrap();
    let start_hash = wasiverse_catalog::sha256_hex(&start_wasm);

    // 1. Populate guarded disk cache from the real start-function module.
    {
        let eng1 = SandboxEngine::with_ticker(
            PoolConfig::on_demand(),
            CacheConfig {
                dir: Some(cache_dir.clone()),
                ..CacheConfig::default()
            },
            EpochTicker::manual(),
        )
        .unwrap();
        let (_m1, h1) = eng1
            .load_or_compile_wasm_file(&wasm_path, Some(&start_hash))
            .unwrap();
        assert_eq!(h1, start_hash);
    }

    // 2. Swap disk file to a start-free module while passing the cached start-function hash.
    //    Fresh engine MUST load `has_start_section=true` from the verified cache sidecar rather
    //    than trusting the swapped disk path, so max_fuel=500 still traps OutOfFuel.
    std::fs::write(&wasm_path, &benign_wasm).unwrap();
    let eng2 = SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: Some(cache_dir),
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();
    let (m2, h2) = eng2
        .load_or_compile_wasm_file(&wasm_path, Some(&start_hash))
        .unwrap();
    assert_eq!(h2, start_hash);
    let pre2 = eng2.prepare_module(&m2, false).unwrap();
    let out = eng2
        .run_sync(
            pre2,
            RunConfig {
                entrypoint: Entrypoint::Command,
                max_fuel: Some(500),
                fuel_slice: 100,
                ..RunConfig::default()
            },
            |seq, _| HostReply::Slept { seq },
        )
        .unwrap();
    assert_eq!(out.termination, Termination::OutOfFuel);
}

#[cfg(all(unix, feature = "os-fs"))]
#[test]
fn grant_identity_check_refuses_symlink_swap_under_path() {
    use std::os::unix::fs::symlink;

    let tmp = TempDir::new().unwrap();
    let real_target = tmp.path().join("real");
    let link_path = tmp.path().join("link_grant");
    std::fs::create_dir_all(&real_target).unwrap();
    symlink(&real_target, &link_path).unwrap();

    let sandbox = SandboxEngine::with_ticker(
        PoolConfig::on_demand(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .unwrap();
    let grant = HostGrant {
        host_path: link_path,
        guest_path: "/data".to_string(),
        writable: false,
    };
    let res = sandbox.prepare_host_grants(&[grant], &GrantJudgeContext::default());
    assert!(
        matches!(res, Err(CoreError::InvalidGrant(_))),
        "symlink grant must be refused by identity-checked grant preparation"
    );
}

#[cfg(windows)]
#[test]
fn windows_cache_guard_refuses_world_writable_directory() {
    use std::process::Command;

    let tmp = TempDir::new().unwrap();
    let bad_dir = tmp.path().join("world_writable_cache");
    std::fs::create_dir_all(&bad_dir).unwrap();
    // Grant Everyone (*S-1-1-0) write access on the temporary cache directory.
    let status = Command::new("icacls")
        .arg(&bad_dir)
        .arg("/grant")
        .arg("*S-1-1-0:(OI)(CI)W")
        .status()
        .expect("icacls must run on Windows");
    assert!(status.success(), "icacls grant failed");

    let res = wasiverse_core::platform::verify_existing_cache_dir(&bad_dir, false);
    assert!(
        res.is_err(),
        "Windows cache guard must refuse a directory writable by Everyone"
    );
}

/// A folder given to SYSTEM, the administrators, and OWNER RIGHTS is its owner's alone, and it
/// is how Python makes a folder for one user, `tempfile.mkdtemp` among its callers. A cache
/// there is accepted, and so is a file made in it, which inherits the same entries.
#[cfg(windows)]
#[test]
fn windows_cache_guard_accepts_a_folder_given_to_its_owner_by_owner_rights() {
    use std::process::Command;

    let tmp = TempDir::new().unwrap();
    let dir = tmp.path().join("owners_alone");
    std::fs::create_dir_all(&dir).unwrap();
    // Drop what the folder inherits, then grant full control to SYSTEM (S-1-5-18), the
    // administrators (S-1-5-32-544), and OWNER RIGHTS (S-1-3-4), for it and what is made in it.
    let status = Command::new("icacls")
        .arg(&dir)
        .arg("/inheritance:r")
        .arg("/grant:r")
        .arg("*S-1-5-18:(OI)(CI)F")
        .arg("*S-1-5-32-544:(OI)(CI)F")
        .arg("*S-1-3-4:(OI)(CI)F")
        .status()
        .expect("icacls must run on Windows");
    assert!(status.success(), "icacls grant failed");

    wasiverse_core::platform::verify_existing_cache_dir(&dir, false)
        .expect("a folder given to its owner by OWNER RIGHTS is a private cache folder");
    std::fs::write(dir.join("entry.cwasm"), b"bytes").unwrap();
    wasiverse_core::platform::open_verified_cache_file(&dir, "entry.cwasm", false)
        .expect("a file that inherits OWNER RIGHTS is a private cache file");

    // The same folder with one more entry, for everyone, is still refused.
    let status = Command::new("icacls")
        .arg(&dir)
        .arg("/grant")
        .arg("*S-1-1-0:(OI)(CI)W")
        .status()
        .expect("icacls must run on Windows");
    assert!(status.success(), "icacls grant failed");
    assert!(wasiverse_core::platform::verify_existing_cache_dir(&dir, false).is_err());
}

/// The pin of a program's portable precompiled module for this host, as a download reads it from
/// the catalog.
fn pin_of(
    program: &wasiverse_catalog::ProgramEntry,
) -> wasiverse_core::cache::PinnedPrecompiled<'_> {
    let platform = wasiverse_catalog::current_host_platform();
    let cwasm = program
        .precompiled_for(platform, "portable")
        .expect("a pinned precompiled module for this host");
    wasiverse_core::cache::PinnedPrecompiled {
        program: &program.name,
        sha256: &cwasm.sha256,
        asset_name: &cwasm.asset_name,
        program_sha256: &program.primary_guest_file().expect("a guest").sha256,
        cpu_profile: "portable",
        engine_compat_hash: cwasm.engine_compat_hash.as_deref(),
    }
}

/// A saved image's file begins with wasiverse's own first line. A file another product wrote,
/// which begins with its own line, is refused by name rather than read as a damaged one.
#[test]
fn a_snapshot_file_names_wasiverse_and_another_products_file_is_refused_by_name() {
    let tmp = TempDir::new().unwrap();
    let path = tmp.path().join("one.snap");
    let image = vec![0u8; 65536];
    let origin = wasiverse_core::snapshot::SnapshotProvenance {
        program: "python".to_string(),
        made_at: "2026-12-18T00:00:00Z".to_string(),
        ..Default::default()
    }
    .prelude_origin(&image, "", None);
    let snap = wasiverse_core::snapshot::Snapshot::from_raw(image, origin).unwrap();
    snap.save(&path).unwrap();
    let saved = std::fs::read(&path).unwrap();
    assert!(saved.starts_with(b"wasiverse snapshot\n"));
    let loaded = wasiverse_core::snapshot::Snapshot::load(&path).unwrap();
    assert_eq!(loaded.origin().wasiverse_version, env!("CARGO_PKG_VERSION"));

    let mut other = b"wasi-python snapshot\n".to_vec();
    other.extend_from_slice(&saved[b"wasiverse snapshot\n".len()..]);
    std::fs::write(&path, other).unwrap();
    let err = wasiverse_core::snapshot::Snapshot::load(&path).unwrap_err();
    assert!(
        err.to_string()
            .contains("is a wasi-python snapshot, not a wasiverse one"),
        "{err}"
    );
}

/// A saved image, and the three parts of its file: the first line, the header, and the
/// compressed memory after them.
fn saved_parts(path: &std::path::Path) -> (Vec<u8>, serde_json::Value, Vec<u8>) {
    let image = vec![0u8; 65536];
    let origin = wasiverse_core::snapshot::SnapshotProvenance {
        program: "python".to_string(),
        made_at: "2026-12-18T00:00:00Z".to_string(),
        ..Default::default()
    }
    .prelude_origin(&image, "", None);
    let snap = wasiverse_core::snapshot::Snapshot::from_raw(image, origin).unwrap();
    snap.save(path).unwrap();
    let saved = std::fs::read(path).unwrap();
    let magic_end = saved.iter().position(|&b| b == b'\n').unwrap() + 1;
    let header_end = magic_end + saved[magic_end..].iter().position(|&b| b == b'\n').unwrap();
    let header = serde_json::from_slice(&saved[magic_end..header_end]).unwrap();
    (
        saved[..magic_end].to_vec(),
        header,
        saved[header_end..].to_vec(),
    )
}

/// What loading the file of `magic`, `header` and `rest` answers.
fn load_written(path: &std::path::Path, magic: &[u8], header: &[u8], rest: &[u8]) -> String {
    let mut file = magic.to_vec();
    file.extend_from_slice(header);
    file.extend_from_slice(rest);
    std::fs::write(path, file).unwrap();
    match wasiverse_core::snapshot::Snapshot::load(path) {
        Ok(_) => "loaded".to_string(),
        Err(e) => e.to_string(),
    }
}

/// A saved image's header names the image's size and the sandbox paths under the words the
/// engine uses for them. A file of another format, older or newer, is refused by its version
/// before any other field of its header is read; a damaged file is refused as damaged.
#[test]
fn a_snapshot_file_of_another_format_is_refused_by_its_version() {
    let tmp = TempDir::new().unwrap();
    let path = tmp.path().join("one.snap");
    let (magic, header, rest) = saved_parts(&path);
    assert_eq!(header["origin"]["memory_bytes"], 65536);
    assert_eq!(header["origin"]["sandbox_paths"], serde_json::json!([]));

    let mut earlier = header.clone();
    earlier["format"] = 1.into();
    let origin = earlier["origin"].as_object_mut().unwrap();
    let size = origin.remove("memory_bytes").unwrap();
    let paths = origin.remove("sandbox_paths").unwrap();
    origin.remove("program");
    origin.insert("image_bytes".to_string(), size);
    origin.insert("guest_paths".to_string(), paths);
    let earlier = serde_json::to_vec(&earlier).unwrap();
    assert_eq!(
        load_written(&path, &magic, &earlier, &rest),
        "snapshot mismatch: unsupported snapshot format version 1"
    );

    let mut later = header.clone();
    later["format"] = 4.into();
    later["origin"]["a_field_of_a_later_engine"] = true.into();
    later["origin"].as_object_mut().unwrap().remove("home");
    let later = serde_json::to_vec(&later).unwrap();
    assert_eq!(
        load_written(&path, &magic, &later, &rest),
        "snapshot mismatch: unsupported snapshot format version 4"
    );

    let mut unnamed = header.clone();
    unnamed["origin"].as_object_mut().unwrap().remove("program");
    let unnamed = serde_json::to_vec(&unnamed).unwrap();
    assert!(
        load_written(&path, &magic, &unnamed, &rest).starts_with(
            "snapshot mismatch: corrupt snapshot header JSON: missing field `program`"
        ),
    );

    let whole = serde_json::to_vec(&header).unwrap();
    assert_eq!(load_written(&path, &magic, &whole, &rest), "loaded");
    assert!(
        load_written(&path, &magic, b"{not json", &rest)
            .starts_with("snapshot mismatch: corrupt snapshot header JSON: "),
    );
    assert!(
        load_written(&path, &magic, b"{\"codec\":\"zlib\"}", &rest)
            .starts_with("snapshot mismatch: corrupt snapshot header JSON: "),
    );
    assert_eq!(
        load_written(&path, &magic, &whole, &rest[..rest.len() / 2]),
        "snapshot mismatch: failed decompressing snapshot memory: incomplete deflate stream"
    );
}

/// The engine's own door for a file of the caller's own holds it to the default compile limits,
/// so a function whose estimated compile cost is over the default is refused uncompiled.
#[test]
fn run_wasm_holds_a_file_to_the_default_compile_limits() {
    let branches = "(br_if 0 (i32.const 0))".repeat(30_000);
    let wasm = wat::parse_str(format!(
        r#"(module (memory (export "memory") 1) (func (export "_start") {branches}))"#
    ))
    .unwrap();
    let sandbox = test_engine(EpochTicker::manual());
    let started = std::time::Instant::now();
    let refused = sandbox.run_wasm(&wasm, RunConfig::default(), |seq, _| HostReply::Slept {
        seq,
    });
    match refused {
        Err(e) => assert!(
            e.to_string().contains("over max_wasm_function_cost (1000)"),
            "{e}"
        ),
        Ok(out) => panic!("compiled and ran: {:?}", out.termination),
    }
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "the refusal came after a compile"
    );
}
