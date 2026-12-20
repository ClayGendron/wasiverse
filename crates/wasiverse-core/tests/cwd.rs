#![forbid(unsafe_code)]
//! The working directory a call names, as the core checks it in `RunConfig` and `SessionConfig`
//! and hands it to the guest as `PWD`.

use std::collections::BTreeMap;
use std::sync::Arc;
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, RunConfig, SessionConfig};
use wasiverse_core::epoch::EpochTicker;
use wasiverse_core::error::{CoreError, Termination};
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::step::HostReply;
use wasiverse_core::wasi_p1::{MemFs, MountBackend, MountSpec};

const ENV_PRINT: &str = include_str!("../../../conformance/fixtures/env_print.wat");

fn engine() -> SandboxEngine {
    SandboxEngine::with_ticker(
        PoolConfig::single_slot(),
        CacheConfig {
            dir: None,
            ..CacheConfig::default()
        },
        EpochTicker::manual(),
    )
    .expect("single-slot sandbox engine")
}

fn mem_mount(guest: &str) -> MountSpec {
    MountSpec::new(
        guest,
        false,
        MountBackend::Inline(Arc::new(MemFs::new(false, 1024))),
    )
}

fn builtin_mount(guest: &str) -> MountSpec {
    MountSpec::builtin(
        guest,
        MountBackend::Inline(Arc::new(MemFs::new(false, 1024))),
    )
}

/// One refused call: its `cwd`, the keys of its `env`, its mounts, and words its error holds.
struct Refusal {
    cwd: Option<&'static str>,
    env: Vec<&'static str>,
    mounts: Vec<MountSpec>,
    words: &'static str,
}

/// Every refusal the rule makes.
fn refusals() -> Vec<Refusal> {
    let table = vec![
        (Some("work"), vec![], vec![mem_mount("/")], "absolute"),
        (Some(""), vec![], vec![mem_mount("/")], "absolute"),
        (
            Some("/a/../b"),
            vec![],
            vec![mem_mount("/")],
            "plain sandbox path",
        ),
        (
            Some("/a/./b"),
            vec![],
            vec![mem_mount("/")],
            "plain sandbox path",
        ),
        (
            Some("/work/"),
            vec![],
            vec![mem_mount("/")],
            "plain sandbox path",
        ),
        (
            Some("/a//b"),
            vec![],
            vec![mem_mount("/")],
            "plain sandbox path",
        ),
        (Some("/a\0b"), vec![], vec![mem_mount("/")], "NUL"),
        (
            Some("/work"),
            vec!["PWD"],
            vec![mem_mount("/")],
            "name the working directory with cwd",
        ),
        (
            None,
            vec!["PWD"],
            vec![],
            "name the working directory with cwd",
        ),
        (
            Some("/elsewhere"),
            vec![],
            vec![mem_mount("/data")],
            "serves",
        ),
        (
            Some("/data"),
            vec![],
            vec![mem_mount("/data/a"), mem_mount("/data/b")],
            "serves",
        ),
        (
            Some("/usr/local"),
            vec![],
            vec![builtin_mount("/usr/local")],
            "serves",
        ),
    ];
    table
        .into_iter()
        .map(|(cwd, env, mounts, words)| Refusal {
            cwd,
            env,
            mounts,
            words,
        })
        .collect()
}

fn env_of(keys: &[&str]) -> BTreeMap<String, String> {
    keys.iter()
        .map(|k| (k.to_string(), "/x".to_string()))
        .collect()
}

#[test]
fn run_config_refuses_each_bad_cwd_before_the_guest_starts() {
    let sandbox = engine();
    let wasm = wat::parse_str(ENV_PRINT).unwrap();
    for Refusal {
        cwd,
        env,
        mounts,
        words,
    } in refusals()
    {
        let pre = sandbox.prepare_arbitrary_wasm(&wasm, false, None).unwrap();
        let config = RunConfig {
            cwd: cwd.map(str::to_string),
            env: env_of(&env),
            mounts,
            ..RunConfig::default()
        };
        match sandbox.start_step_machine(pre, config) {
            Err(CoreError::InvalidCwd(msg)) => assert!(msg.contains(words), "{cwd:?}: {msg}"),
            Err(other) => panic!("{cwd:?}: wrong error {other}"),
            Ok(_) => panic!("{cwd:?} with env {env:?} was accepted"),
        }
    }
}

#[test]
fn session_config_refuses_each_bad_cwd_before_the_guest_starts() {
    let sandbox = engine();
    let wasm = wat::parse_str(ENV_PRINT).unwrap();
    for Refusal {
        cwd,
        env,
        mounts,
        words,
    } in refusals()
    {
        let pre = sandbox.prepare_arbitrary_wasm(&wasm, false, None).unwrap();
        let config = SessionConfig {
            cwd: cwd.map(str::to_string),
            env: env_of(&env),
            mounts,
            ..SessionConfig::default()
        };
        match sandbox.open_session(pre, config, |seq, _| HostReply::Slept { seq }) {
            Err(CoreError::InvalidCwd(msg)) => assert!(msg.contains(words), "{cwd:?}: {msg}"),
            Err(other) => panic!("{cwd:?}: wrong error {other}"),
            Ok(_) => panic!("{cwd:?} with env {env:?} was accepted"),
        }
    }
}

#[test]
fn a_starting_image_takes_no_cwd_and_no_pwd() {
    let sandbox = engine();
    let wasm = wat::parse_str(ENV_PRINT).unwrap();
    for (cwd, env) in [(Some("/"), vec![]), (None, vec!["PWD"])] {
        let pre = sandbox.prepare_arbitrary_wasm(&wasm, false, None).unwrap();
        let config = SessionConfig {
            cwd: cwd.map(str::to_string),
            env: env_of(&env),
            ..SessionConfig::default()
        };
        let res = sandbox.prepare_snapshot(
            pre,
            config,
            "",
            SnapshotProvenance {
                program: "python".to_string(),
                binary_sha256: String::new(),
                library_sha256: String::new(),
                home: String::new(),
                sandbox_paths: Vec::new(),
                env_names: Vec::new(),
                made_at: String::new(),
                ..SnapshotProvenance::default()
            },
            |seq, _| HostReply::Slept { seq },
        );
        assert!(
            matches!(res, Err(CoreError::InvalidCwd(_))),
            "{cwd:?} {env:?}"
        );
    }
}

fn printed_env(cwd: Option<&str>, mounts: Vec<MountSpec>) -> String {
    let sandbox = engine();
    let wasm = wat::parse_str(ENV_PRINT).unwrap();
    let config = RunConfig {
        cwd: cwd.map(str::to_string),
        env: BTreeMap::from([("FOO".to_string(), "1".to_string())]),
        mounts,
        ..RunConfig::default()
    };
    let out = sandbox
        .run_wasm(&wasm, config, |seq, _| HostReply::Slept { seq })
        .unwrap();
    assert_eq!(out.termination, Termination::Exited(0));
    String::from_utf8(out.stdout).unwrap()
}

#[test]
fn a_served_cwd_becomes_pwd_and_none_sets_nothing() {
    assert_eq!(
        printed_env(Some("/work"), vec![mem_mount("/")]),
        "FOO=1\nPWD=/work\n"
    );
    assert_eq!(
        printed_env(Some("/data/sub"), vec![mem_mount("/data")]),
        "FOO=1\nPWD=/data/sub\n"
    );
    assert_eq!(printed_env(Some("/"), vec![]), "FOO=1\nPWD=/\n");
    assert_eq!(printed_env(None, vec![mem_mount("/")]), "FOO=1\n");
}
