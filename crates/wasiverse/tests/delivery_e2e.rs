#![forbid(unsafe_code)]
//! End-to-end subprocess tests for `wasiverse` CLI delivery, `.cwasm` cache, and isolation.

use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::thread;
use tempfile::TempDir;
use wasiverse_catalog::{current_host_platform, sha256_hex};
use wasiverse_core::config::PoolConfig;
use wasiverse_core::{SandboxEngine, host_target_triple};

fn cli_bin() -> &'static str {
    env!("CARGO_BIN_EXE_wasiverse")
}

/// Minimal wasm32-wasip1 module that writes `"hello-precompiled\n"` to stdout and exits 0.
fn demo_guest_wasm() -> Vec<u8> {
    let wat_src = r#"
        (module
          (import "wasi_snapshot_preview1" "fd_write"
            (func $fd_write (param i32 i32 i32 i32) (result i32)))
          (import "wasi_snapshot_preview1" "proc_exit"
            (func $proc_exit (param i32)))
          (memory (export "memory") 1)
          (data (i32.const 16) "hello-precompiled\n")
          (func (export "_start")
            (i32.store (i32.const 0) (i32.const 16))
            (i32.store (i32.const 4) (i32.const 18))
            (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))
            (call $proc_exit (i32.const 0))
          )
        )
    "#;
    wat::parse_str(wat_src).expect("valid demo wat")
}

fn bad_import_wasm() -> Vec<u8> {
    let wat_src = r#"
        (module
          (import "env" "evil" (func $evil))
          (func (export "_start") (call $evil))
        )
    "#;
    wat::parse_str(wat_src).expect("valid bad-import wat")
}

struct LoopbackServer {
    base_url: String,
    hits: Arc<AtomicUsize>,
    stop: Arc<AtomicBool>,
    addr: std::net::SocketAddr,
    join: Option<thread::JoinHandle<()>>,
}

impl LoopbackServer {
    fn start(routes: BTreeMap<String, Vec<u8>>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().expect("local addr");
        let hits = Arc::new(AtomicUsize::new(0));
        let stop = Arc::new(AtomicBool::new(false));
        let hits_c = Arc::clone(&hits);
        let stop_c = Arc::clone(&stop);
        let join = thread::spawn(move || {
            for stream in listener.incoming() {
                if stop_c.load(Ordering::Acquire) {
                    break;
                }
                let Ok(mut s) = stream else { break };
                let mut req_buf = [0u8; 4096];
                let Ok(n) = s.read(&mut req_buf) else {
                    continue;
                };
                if n == 0 {
                    continue;
                }
                let req = String::from_utf8_lossy(&req_buf[..n]);
                let path = req
                    .lines()
                    .next()
                    .and_then(|l| l.split_whitespace().nth(1))
                    .unwrap_or("/");
                if path == "/__shutdown" {
                    let _ = s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
                    break;
                }
                hits_c.fetch_add(1, Ordering::AcqRel);
                if let Some(body) = routes.get(path) {
                    let hdr = format!(
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        body.len()
                    );
                    let _ = s.write_all(hdr.as_bytes());
                    let _ = s.write_all(body);
                } else {
                    let _ = s.write_all(
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                    );
                }
            }
        });
        Self {
            base_url: format!("http://{addr}"),
            hits,
            stop,
            addr,
            join: Some(join),
        }
    }

    fn hit_count(&self) -> usize {
        self.hits.load(Ordering::Acquire)
    }

    // Only the tests of a build made for tests count requests twice.
    #[cfg_attr(not(feature = "test-switches"), allow(dead_code))]
    fn reset_hits(&self) {
        self.hits.store(0, Ordering::Release);
    }
}

impl Drop for LoopbackServer {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Ok(mut s) = std::net::TcpStream::connect(self.addr) {
            let _ = s.write_all(b"GET /__shutdown HTTP/1.1\r\nHost: localhost\r\n\r\n");
        }
        if let Some(j) = self.join.take() {
            let _ = j.join();
        }
    }
}

struct DemoFixture {
    _tmp: TempDir,
    manifest_path: PathBuf,
    wasm_zst: Vec<u8>,
    cwasm_zst: Vec<u8>,
    wasm_sha: String,
    cwasm_sha: String,
    wasm_len: usize,
    cwasm_len: usize,
    wasm_zst_sha: String,
    cwasm_zst_sha: String,
    compat_hash: String,
}

fn build_demo_fixture() -> DemoFixture {
    let tmp = TempDir::new().expect("tempdir");
    let wasm = demo_guest_wasm();
    let target = host_target_triple().expect("host triple");
    let pool_cfg = PoolConfig::on_demand();
    let cwasm = SandboxEngine::precompile_for_target(&pool_cfg, target, &wasm)
        .expect("precompile demo wasm");
    let compat_hash =
        SandboxEngine::engine_compat_hash_for_target(&pool_cfg, target).expect("compat hash");
    let wasm_zst = zstd::stream::encode_all(wasm.as_slice(), 3).expect("zstd wasm");
    let cwasm_zst = zstd::stream::encode_all(cwasm.as_slice(), 3).expect("zstd cwasm");
    let wasm_sha = sha256_hex(&wasm);
    let cwasm_sha = sha256_hex(&cwasm);
    let wasm_zst_sha = sha256_hex(&wasm_zst);
    let cwasm_zst_sha = sha256_hex(&cwasm_zst);
    let platform = current_host_platform();
    let manifest_toml = format!(
        r#"
schema_version = 1
release_tag = "v0.1.0-test"
wasmtime_version = "51.0"
base_url = "https://example.invalid/releases/download"

[[programs]]
name = "demo"
aliases = ["demo-alias"]
tier = 1
version = "0.1.0"
license = "Apache-2.0"
exec_model = "command"
description = "Demo test guest"

[[programs.files]]
role = "plain"
local_path = "demo.wasm"
asset_name = "demo.wasm.zst"
sha256 = "{wasm_sha}"
size_bytes = {wasm_len}
compressed_sha256 = "{wasm_zst_sha}"
compressed_size_bytes = {wasm_zst_len}

[[programs.files]]
role = "cwasm"
local_path = "demo.cwasm"
asset_name = "demo-{platform}-portable.cwasm.zst"
sha256 = "{cwasm_sha}"
size_bytes = {cwasm_len}
compressed_sha256 = "{cwasm_zst_sha}"
compressed_size_bytes = {cwasm_zst_len}
platform = "{platform}"
cpu_profile = "portable"
engine_compat_hash = "{compat_hash}"
"#,
        wasm_len = wasm.len(),
        wasm_zst_len = wasm_zst.len(),
        cwasm_len = cwasm.len(),
        cwasm_zst_len = cwasm_zst.len(),
    );
    let manifest_path = tmp.path().join("manifest.toml");
    std::fs::write(&manifest_path, manifest_toml).expect("write manifest");
    DemoFixture {
        _tmp: tmp,
        manifest_path,
        wasm_zst,
        cwasm_zst,
        wasm_sha,
        cwasm_sha,
        wasm_len: wasm.len(),
        cwasm_len: cwasm.len(),
        wasm_zst_sha,
        cwasm_zst_sha,
        compat_hash,
    }
}

fn has_temp_files(dir: &Path) -> bool {
    if !dir.exists() {
        return false;
    }
    let mut stack = vec![dir.to_path_buf()];
    while let Some(cur) = stack.pop() {
        if let Ok(rd) = std::fs::read_dir(&cur) {
            for ent in rd.flatten() {
                let p = ent.path();
                if p.is_dir() {
                    stack.push(p);
                } else if ent.file_name().to_string_lossy().contains(".tmp.") {
                    return true;
                }
            }
        }
    }
    false
}

#[test]
fn bare_download_exits_2_catalog_succeeds_and_run_with_downloads_off_exits_3() {
    let bare = Command::new(cli_bin()).arg("download").output().unwrap();
    assert_eq!(bare.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&bare.stderr);
    assert!(
        stderr.contains("PROGRAM"),
        "bare download should print catalog: {stderr}"
    );

    let cat = Command::new(cli_bin())
        .args(["catalog", "--json"])
        .output()
        .unwrap();
    assert!(cat.status.success());
    let parsed: serde_json::Value = serde_json::from_slice(&cat.stdout).unwrap();
    assert_eq!(parsed["programs"].as_array().unwrap().len(), 9);

    let empty_dir = TempDir::new().unwrap();
    let missing = Command::new(cli_bin())
        .args([
            "run",
            "--no-download",
            "--program",
            "awk",
            "--store",
            empty_dir.path().to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(missing.status.code(), Some(3));
    let m_err = String::from_utf8_lossy(&missing.stderr);
    assert!(m_err.contains("run 'wasiverse download awk'"), "{m_err}");
}

/// A catalog of the caller's own installs no compiled module: the cache stays empty.
#[test]
fn a_catalog_of_the_callers_own_installs_no_compiled_module() {
    let fx = build_demo_fixture();
    let platform = current_host_platform();
    let mut routes = BTreeMap::new();
    routes.insert(
        "/v0.1.0-test/demo.wasm.zst".to_string(),
        fx.wasm_zst.clone(),
    );
    routes.insert(
        format!("/v0.1.0-test/demo-{platform}-portable.cwasm.zst"),
        fx.cwasm_zst.clone(),
    );
    let server = LoopbackServer::start(routes);

    let store_tmp = TempDir::new().unwrap();
    let cache_tmp = TempDir::new().unwrap();

    let no_cwasm_cache = cache_tmp.path().join("no-cwasm-cache");
    let dl_no_cwasm = Command::new(cli_bin())
        .args([
            "download",
            "--programs",
            "demo",
            "--catalog",
            fx.manifest_path.to_str().unwrap(),
            "--store",
            store_tmp.path().to_str().unwrap(),
            "--cache-dir",
            no_cwasm_cache.to_str().unwrap(),
            "--base-url",
            &server.base_url,
        ])
        .output()
        .unwrap();
    assert!(
        dl_no_cwasm.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&dl_no_cwasm.stderr)
    );
    assert!(!no_cwasm_cache.exists() || std::fs::read_dir(&no_cwasm_cache).unwrap().count() == 0);
    // The program alone is fetched; the compiled module is not even asked for.
    assert_eq!(server.hit_count(), 1);
}

/// In a build made for tests, a catalog of the caller's own may fill a cache folder of the
/// caller's own, so the tests can check the precompiled path end to end.
#[cfg(feature = "test-switches")]
#[test]
fn precompiled_download_runs_fresh_subprocess_zero_compile_and_readonly_fastpath() {
    let fx = build_demo_fixture();
    let platform = current_host_platform();
    let mut routes = BTreeMap::new();
    routes.insert(
        "/v0.1.0-test/demo.wasm.zst".to_string(),
        fx.wasm_zst.clone(),
    );
    routes.insert(
        format!("/v0.1.0-test/demo-{platform}-portable.cwasm.zst"),
        fx.cwasm_zst.clone(),
    );
    let server = LoopbackServer::start(routes);

    let store_tmp = TempDir::new().unwrap();
    let cache_tmp = TempDir::new().unwrap();
    let cache_dir = cache_tmp.path().join("guarded-cache");

    // Explicit non-default test cache with --allow-test-catalog-modules ingests .cwasm + .blake3.
    let dl = Command::new(cli_bin())
        .args([
            "download",
            "--programs",
            "demo",
            "--catalog",
            fx.manifest_path.to_str().unwrap(),
            "--allow-test-catalog-modules",
            "--store",
            store_tmp.path().to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--base-url",
            &server.base_url,
        ])
        .output()
        .unwrap();
    assert!(
        dl.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&dl.stderr)
    );
    assert!(!has_temp_files(store_tmp.path()));

    // Fresh child subprocess MUST load precompiled .cwasm with compiled == 0 && loaded == 1!
    let run_out = Command::new(cli_bin())
        .args([
            "run",
            "--program",
            "demo",
            "--catalog",
            fx.manifest_path.to_str().unwrap(),
            "--store",
            store_tmp.path().to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--json",
        ])
        .output()
        .unwrap();
    assert!(
        run_out.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&run_out.stderr)
    );
    let v: serde_json::Value = serde_json::from_slice(&run_out.stdout).unwrap();
    assert_eq!(v["exit_code"], 0);
    assert_eq!(v["stdout"], "hello-precompiled\n");
    assert_eq!(v["stats"]["compiled"], 0, "expected 0 compiles: {v}");
    assert_eq!(
        v["stats"]["loaded_from_cache"], 1,
        "expected 1 cached load: {v}"
    );

    // Second download against an already-staged store must perform ZERO HTTP requests
    // (and on Unix, succeed with the store directories marked 0555 read-only).
    #[cfg(unix)]
    let tag_dir = store_tmp.path().join("v0.1.0-test");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&tag_dir, std::fs::Permissions::from_mode(0o555)).unwrap();
        std::fs::set_permissions(store_tmp.path(), std::fs::Permissions::from_mode(0o555)).unwrap();
    }
    server.reset_hits();
    let ro_dl = Command::new(cli_bin())
        .args([
            "download",
            "--programs",
            "demo",
            "--catalog",
            fx.manifest_path.to_str().unwrap(),
            "--allow-test-catalog-modules",
            "--store",
            store_tmp.path().to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--base-url",
            &server.base_url,
        ])
        .output()
        .unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(store_tmp.path(), std::fs::Permissions::from_mode(0o755)).unwrap();
        std::fs::set_permissions(&tag_dir, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    assert!(
        ro_dl.status.success(),
        "readonly fast-path download failed: {}",
        String::from_utf8_lossy(&ro_dl.stderr)
    );
    assert_eq!(
        server.hit_count(),
        0,
        "already-staged fast-path must make 0 HTTP calls"
    );

    // Verify clean cache exits 0; corrupting a byte in cached .cwasm makes verify --cache exit 1.
    let v_ok = Command::new(cli_bin())
        .args([
            "verify",
            "--programs",
            "demo",
            "--catalog",
            fx.manifest_path.to_str().unwrap(),
            "--store",
            store_tmp.path().to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--cache",
        ])
        .output()
        .unwrap();
    assert!(
        v_ok.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&v_ok.stderr)
    );

    let cwasm_file = std::fs::read_dir(&cache_dir)
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .find(|p| p.extension().and_then(|s| s.to_str()) == Some("cwasm"))
        .expect("cached .cwasm file");
    let mut corrupted = std::fs::read(&cwasm_file).unwrap();
    corrupted[0] ^= 0xff;
    std::fs::write(&cwasm_file, corrupted).unwrap();

    let v_bad = Command::new(cli_bin())
        .args([
            "verify",
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--cache",
        ])
        .output()
        .unwrap();
    assert_eq!(v_bad.status.code(), Some(1));
}

#[test]
fn tampered_compressed_and_unpacked_assets_fail_leaving_zero_temp_files() {
    let fx = build_demo_fixture();
    let _ = (
        fx.wasm_sha.len(),
        fx.cwasm_sha.len(),
        fx.wasm_len,
        fx.cwasm_len,
        fx.wasm_zst_sha.len(),
        fx.cwasm_zst_sha.len(),
        fx.compat_hash.len(),
    );

    // Case 1: tampered compressed bytes (fails compressed_sha256).
    let mut bad_compressed = fx.wasm_zst.clone();
    bad_compressed[0] ^= 0x01;
    let mut routes1 = BTreeMap::new();
    routes1.insert("/v0.1.0-test/demo.wasm.zst".to_string(), bad_compressed);
    let s1 = LoopbackServer::start(routes1);
    let d1 = TempDir::new().unwrap();
    let r1 = Command::new(cli_bin())
        .args([
            "download",
            "--programs",
            "demo",
            "--catalog",
            fx.manifest_path.to_str().unwrap(),
            "--store",
            d1.path().to_str().unwrap(),
            "--base-url",
            &s1.base_url,
        ])
        .output()
        .unwrap();
    assert_eq!(r1.status.code(), Some(1));
    assert!(!has_temp_files(d1.path()));
    assert!(!d1.path().join("v0.1.0-test/demo.wasm").exists());

    // Case 2: valid zstd stream matching compressed_sha256 but unpacking to wrong unpacked SHA-256.
    let wrong_payload = vec![0x42u8; fx.wasm_len];
    let wrong_zst = zstd::stream::encode_all(wrong_payload.as_slice(), 3).unwrap();
    let wrong_zst_sha = sha256_hex(&wrong_zst);
    let manifest2 = format!(
        r#"
schema_version = 1
release_tag = "v0.1.0-test"
wasmtime_version = "51.0"
base_url = "https://example.invalid/releases/download"

[[programs]]
name = "demo"
tier = 1
version = "0.1.0"
license = "Apache-2.0"
exec_model = "command"
description = "Tampered unpacked test"

[[programs.files]]
role = "plain"
local_path = "demo.wasm"
asset_name = "demo.wasm.zst"
sha256 = "{}"
size_bytes = {}
compressed_sha256 = "{wrong_zst_sha}"
compressed_size_bytes = {}
"#,
        fx.wasm_sha,
        fx.wasm_len,
        wrong_zst.len()
    );
    let d2 = TempDir::new().unwrap();
    let m2_path = d2.path().join("m2.toml");
    std::fs::write(&m2_path, manifest2).unwrap();
    let mut routes2 = BTreeMap::new();
    routes2.insert("/v0.1.0-test/demo.wasm.zst".to_string(), wrong_zst);
    let s2 = LoopbackServer::start(routes2);
    let store2 = d2.path().join("store");
    let r2 = Command::new(cli_bin())
        .args([
            "download",
            "--programs",
            "demo",
            "--catalog",
            m2_path.to_str().unwrap(),
            "--store",
            store2.to_str().unwrap(),
            "--base-url",
            &s2.base_url,
        ])
        .output()
        .unwrap();
    assert_eq!(r2.status.code(), Some(1));
    assert!(!has_temp_files(&store2));
    assert!(!store2.join("v0.1.0-test/demo.wasm").exists());
}

#[test]
fn arbitrary_wasm_stays_out_of_disk_cache_and_enforces_imports_and_grants() {
    let tmp = TempDir::new().unwrap();
    let good_path = tmp.path().join("demo.wasm");
    let bad_path = tmp.path().join("bad.wasm");
    let cache_dir = tmp.path().join("empty-cache");
    std::fs::write(&good_path, demo_guest_wasm()).unwrap();
    std::fs::write(&bad_path, bad_import_wasm()).unwrap();

    // `wasiverse run --wasm` runs via ArbitraryWasmCache and leaves disk cache untouched.
    let ok = Command::new(cli_bin())
        .args([
            "run",
            "--wasm",
            good_path.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(
        ok.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&ok.stderr)
    );
    assert_eq!(ok.stdout, b"hello-precompiled\n");
    assert!(!cache_dir.exists() || std::fs::read_dir(&cache_dir).unwrap().count() == 0);

    // Disallowed import must fail.
    let bad = Command::new(cli_bin())
        .args(["run", "--wasm", bad_path.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(bad.status.code(), Some(1));
    assert!(
        String::from_utf8_lossy(&bad.stderr).contains("disallowed import"),
        "{}",
        String::from_utf8_lossy(&bad.stderr)
    );

    // Writable grant overlapping cache directory must be refused.
    std::fs::create_dir_all(&cache_dir).unwrap();
    let grant_overlap = Command::new(cli_bin())
        .args([
            "run",
            "--wasm",
            good_path.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--grant-writable",
            &format!("{}:/escape", cache_dir.display()),
        ])
        .output()
        .unwrap();
    assert_eq!(grant_overlap.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&grant_overlap.stderr).contains("overlap"));

    // `wasiverse compile --wasm` without --out exits 2; with --out writes standalone .cwasm.
    let no_out = Command::new(cli_bin())
        .args([
            "compile",
            "--wasm",
            good_path.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(no_out.status.code(), Some(2));

    let out_cwasm = tmp.path().join("standalone.cwasm");
    let with_out = Command::new(cli_bin())
        .args([
            "compile",
            "--wasm",
            good_path.to_str().unwrap(),
            "--out",
            out_cwasm.to_str().unwrap(),
            "--json",
        ])
        .output()
        .unwrap();
    assert!(
        with_out.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&with_out.stderr)
    );
    assert!(out_cwasm.is_file());
    let meta: serde_json::Value = serde_json::from_slice(&with_out.stdout).unwrap();
    assert_eq!(meta["cpu_profile"], "portable");
    assert_eq!(meta["engine_compat_hash"].as_str().unwrap().len(), 16);
}

#[cfg(feature = "test-switches")]
#[test]
fn a_test_catalog_refuses_default_cache_aliases_and_a_missing_record_fails_verify() {
    let fixture = build_demo_fixture();
    let platform = current_host_platform();
    let mut routes = BTreeMap::new();
    routes.insert(
        "/v0.1.0-test/demo.wasm.zst".to_string(),
        fixture.wasm_zst.clone(),
    );
    routes.insert(
        format!("/v0.1.0-test/demo-{platform}-portable.cwasm.zst"),
        fixture.cwasm_zst.clone(),
    );
    let server = LoopbackServer::start(routes);

    let tmp = TempDir::new().unwrap();
    #[cfg(unix)]
    let (fake_base, default_cache, dotdot_alias, rel_arg) = {
        let fake_home = tmp.path().join("home");
        let default_cache = fake_home.join(".cache").join("wasiverse");
        let dotdot_alias = fake_home
            .join(".cache")
            .join("..")
            .join(".cache")
            .join("wasiverse");
        (fake_home, default_cache, dotdot_alias, ".cache/wasiverse")
    };
    #[cfg(windows)]
    let (fake_base, default_cache, dotdot_alias, rel_arg) = {
        let fake_local = tmp.path().join("localappdata");
        let default_cache = fake_local.join("wasiverse").join("cache");
        let dotdot_alias = fake_local
            .join("wasiverse")
            .join("..")
            .join("wasiverse")
            .join("cache");
        (fake_local, default_cache, dotdot_alias, r"wasiverse\cache")
    };
    std::fs::create_dir_all(&default_cache).unwrap();
    let env_other = tmp.path().join("other-cache");
    std::fs::create_dir_all(&env_other).unwrap();
    let store_dir = tmp.path().join("store");

    let run_alias = |cache_arg: &str, cwd: Option<&Path>, extra_env: Option<(&str, &Path)>| {
        let mut cmd = Command::new(cli_bin());
        #[cfg(unix)]
        cmd.env("HOME", &fake_base)
            .env("XDG_CACHE_HOME", fake_base.join(".cache"));
        #[cfg(windows)]
        cmd.env("LOCALAPPDATA", &fake_base);
        cmd.env_remove("WASIVERSE_CACHE").args([
            "download",
            "--programs",
            "demo",
            "--catalog",
            fixture.manifest_path.to_str().unwrap(),
            "--base-url",
            &server.base_url,
            "--store",
            store_dir.to_str().unwrap(),
            "--cache-dir",
            cache_arg,
            "--allow-test-catalog-modules",
        ]);
        if let Some(dir) = cwd {
            cmd.current_dir(dir);
        }
        if let Some((k, v)) = extra_env {
            cmd.env(k, v);
        }
        cmd.output().unwrap()
    };

    // 1. Lexical `..` alias to default user cache must be refused.
    let r1 = run_alias(dotdot_alias.to_str().unwrap(), None, None);
    assert_eq!(r1.status.code(), Some(2), "dotdot alias must be refused");

    // 2. Relative path resolving to default user cache must be refused.
    let r2 = run_alias(rel_arg, Some(&fake_base), None);
    assert_eq!(r2.status.code(), Some(2), "relative alias must be refused");

    // 3. $WASIVERSE_CACHE set elsewhere must still protect default user cache.
    let r3 = run_alias(
        default_cache.to_str().unwrap(),
        None,
        Some(("WASIVERSE_CACHE", &env_other)),
    );
    assert_eq!(
        r3.status.code(),
        Some(2),
        "shadowed default cache must be refused"
    );

    // 4. Symlink pointing to default user cache must be refused.
    #[cfg(unix)]
    {
        let link = tmp.path().join("cache-symlink");
        std::os::unix::fs::symlink(&default_cache, &link).unwrap();
        let r4 = run_alias(link.to_str().unwrap(), None, None);
        assert_eq!(r4.status.code(), Some(2), "symlink alias must be refused");
    }

    // 5. Deleting a .blake3 sidecar must make `verify --cache` exit 1.
    let isolated_cache = tmp.path().join("isolated-cache");
    let ok_dl = run_alias(isolated_cache.to_str().unwrap(), None, None);
    assert!(
        ok_dl.status.success(),
        "isolated cache download should succeed: {}",
        String::from_utf8_lossy(&ok_dl.stderr)
    );
    let sidecars: Vec<_> = std::fs::read_dir(&isolated_cache)
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("blake3"))
        .collect();
    assert!(
        !sidecars.is_empty(),
        "expected at least one .blake3 sidecar"
    );
    for sc in sidecars {
        std::fs::remove_file(sc).unwrap();
    }
    let verify = Command::new(cli_bin())
        .args([
            "verify",
            "--cache",
            "--cache-dir",
            isolated_cache.to_str().unwrap(),
            "--json",
        ])
        .output()
        .unwrap();
    assert_eq!(
        verify.status.code(),
        Some(1),
        "missing sidecar must fail verify --cache: {}",
        String::from_utf8_lossy(&verify.stdout)
    );
    let rep: serde_json::Value = serde_json::from_slice(&verify.stdout).unwrap();
    assert_eq!(rep["ok"], false);
    assert!(rep["cache"]["missing_sidecar"].as_u64().unwrap() >= 1);
}

#[test]
fn run_catalog_program_allows_host_door_and_returns_no_host() {
    // Module importing canonical wasiverse_host::call and calling it once; writes "nohost\n"
    // if call() returns DOOR_NO_HOST (-1), else exits 9.
    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
      (import "wasiverse_host" "call" (func $door_call (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 64) "nohost\n")
      (func (export "host_alloc") (param $n i32) (result i32)
        (i32.const 256)
      )
      (func (export "_start")
        (local $rc i32)
        (local.set $rc (call $door_call (i32.const 64) (i32.const 2) (i32.const 128) (i32.const 132)))
        (if (i32.ne (local.get $rc) (i32.const -1))
          (then (call $proc_exit (i32.const 9)))
        )
        (i32.store (i32.const 0) (i32.const 64))
        (i32.store (i32.const 4) (i32.const 7))
        (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))
      )
    )
    "#;
    let wasm = wat::parse_str(wat).expect("valid door WAT");
    let sha = wasiverse_catalog::sha256_hex(&wasm);
    let tmp = TempDir::new().unwrap();
    let store_dir = tmp.path().join("store");
    let guest_dir = store_dir.join("wasiverse-v0.1.0-test").join("doorprog");
    std::fs::create_dir_all(&guest_dir).unwrap();
    std::fs::write(guest_dir.join("doorprog.wasm"), &wasm).unwrap();

    let manifest_path = tmp.path().join("manifest.toml");
    let manifest = format!(
        r#"
schema_version = 1
release_tag = "wasiverse-v0.1.0-test"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "doorprog"
aliases = ["dp"]
tier = 1
version = "0.1.0"
license = "Apache-2.0"
exec_model = "command"
tools = true
sessions = false
snapshots = false
release_tag = "wasiverse-v0.1.0-test"
description = "door-capable catalog test guest"

[[programs.files]]
role = "plain"
local_path = "doorprog/doorprog.wasm"
asset_name = "doorprog.wasm"
sha256 = "{sha}"
size_bytes = {len}
"#,
        len = wasm.len()
    );
    std::fs::write(&manifest_path, manifest).unwrap();

    let cache_dir = tmp.path().join("cache");
    let out = Command::new(cli_bin())
        .args([
            "run",
            "--program",
            "dp",
            "--catalog",
            manifest_path.to_str().unwrap(),
            "--store",
            store_dir.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "tools catalog program must run cleanly via CLI: stderr={}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(out.stdout, b"nohost\n");
}

#[test]
fn cli_stdlib_mounts_enforce_readonly_defaults_and_avoid_grant_collisions() {
    // Guest enumerates preopens 3..15, attempts to open "probe.txt" for write under each preopen,
    // and prints one line "<preopen_path>:<open_errno>\n" per preopen.
    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "fd_prestat_get" (func $prestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_prestat_dir_name" (func $prestat_name (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 512) "probe.txt")
      (data (i32.const 528) ":OK\n")
      (data (i32.const 536) ":RO\n")
      (func (export "_start")
        (local $fd i32)
        (local $namelen i32)
        (local $open_rc i32)
        (local $out_fd i32)
        (local.set $fd (i32.const 3))
        (block $done
          (loop $next
            (br_if $done (i32.ge_u (local.get $fd) (i32.const 16)))
            (br_if $done (i32.ne (call $prestat_get (local.get $fd) (i32.const 64)) (i32.const 0)))
            (local.set $namelen (i32.load (i32.const 68)))
            (drop (call $prestat_name (local.get $fd) (i32.const 128) (local.get $namelen)))
            ;; write preopen path
            (i32.store (i32.const 0) (i32.const 128))
            (i32.store (i32.const 4) (local.get $namelen))
            (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))
            ;; try creating probe.txt with O_CREAT (1) and FD_WRITE right (64)
            (local.set $open_rc
              (call $path_open
                (local.get $fd)
                (i32.const 0)
                (i32.const 512)
                (i32.const 9)
                (i32.const 1)
                (i64.const 64)
                (i64.const 64)
                (i32.const 0)
                (i32.const 32)))
            (if (i32.eq (local.get $open_rc) (i32.const 0))
              (then
                (local.set $out_fd (i32.load (i32.const 32)))
                (drop (call $fd_close (local.get $out_fd)))
                (i32.store (i32.const 0) (i32.const 528))
                (i32.store (i32.const 4) (i32.const 4))
                (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))
              )
              (else
                (i32.store (i32.const 0) (i32.const 536))
                (i32.store (i32.const 4) (i32.const 4))
                (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))
              )
            )
            (local.set $fd (i32.add (local.get $fd) (i32.const 1)))
            (br $next)
          )
        )
      )
    )
    "#;
    let wasm = wat::parse_str(wat).expect("valid preopen probe WAT");
    let wasm_sha = wasiverse_catalog::sha256_hex(&wasm);
    // Minimal valid empty ZIP archive (End of Central Directory record, 22 bytes).
    let empty_zip: [u8; 22] = [
        0x50, 0x4b, 0x05, 0x06, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    ];
    let zip_sha = wasiverse_catalog::sha256_hex(&empty_zip);

    let tmp = TempDir::new().unwrap();
    let store_dir = tmp.path().join("store");
    let py_dir = store_dir.join("v-test").join("python");
    let pl_dir = store_dir.join("v-test").join("perl");
    std::fs::create_dir_all(&py_dir).unwrap();
    std::fs::create_dir_all(&pl_dir).unwrap();
    std::fs::write(py_dir.join("python.wasm"), &wasm).unwrap();
    std::fs::write(py_dir.join("python-stdlib.zip"), empty_zip).unwrap();
    std::fs::write(pl_dir.join("perl.wasm"), &wasm).unwrap();
    std::fs::write(pl_dir.join("perl-lib.zip"), empty_zip).unwrap();

    let manifest_path = tmp.path().join("manifest.toml");
    let manifest = format!(
        r#"
schema_version = 1
release_tag = "v-test"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "python"
tier = 1
version = "3.15.2"
license = "PSF-2.0"
exec_model = "command"
tools = false
description = "python stdlib mount safety test"

[[programs.files]]
role = "plain"
local_path = "python/python.wasm"
asset_name = "python.wasm"
sha256 = "{wasm_sha}"
size_bytes = {wasm_len}

[[programs.files]]
role = "stdlib"
local_path = "python/python-stdlib.zip"
asset_name = "python-stdlib.zip"
sha256 = "{zip_sha}"
size_bytes = 22

[[programs]]
name = "perl"
tier = 2
version = "5.42.3"
license = "Apache-2.0"
exec_model = "command"
tools = false
description = "perl stdlib mount override test"

[[programs.files]]
role = "plain"
local_path = "perl/perl.wasm"
asset_name = "perl.wasm"
sha256 = "{wasm_sha}"
size_bytes = {wasm_len}

[[programs.files]]
role = "stdlib"
local_path = "perl/perl-lib.zip"
asset_name = "perl-lib.zip"
sha256 = "{zip_sha}"
size_bytes = 22
"#,
        wasm_len = wasm.len()
    );
    std::fs::write(&manifest_path, manifest).unwrap();
    let cache_dir = tmp.path().join("cache");
    let grant_host = tmp.path().join("hostgrant");
    std::fs::create_dir_all(&grant_host).unwrap();

    // 1) python with ZERO grants must have ZERO writable preopens and NO /tmp mount.
    let r_ro = Command::new(cli_bin())
        .args([
            "run",
            "--program",
            "python",
            "--catalog",
            manifest_path.to_str().unwrap(),
            "--store",
            store_dir.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(
        r_ro.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&r_ro.stderr)
    );
    let out_ro = String::from_utf8_lossy(&r_ro.stdout);
    assert!(
        !out_ro.contains(":OK"),
        "zero-grant python run had writable preopen:\n{out_ro}"
    );
    assert!(
        !out_ro.lines().any(|l| l.starts_with("/tmp:")),
        "zero-grant python run must not mount /tmp:\n{out_ro}"
    );

    // 2) python with --grant-writable <host>:/tmp must succeed without Exist collision and allow writing /tmp.
    let tmp_grant = format!("{}:/tmp", grant_host.display());
    let r_tmp = Command::new(cli_bin())
        .args([
            "run",
            "--program",
            "python",
            "--catalog",
            manifest_path.to_str().unwrap(),
            "--store",
            store_dir.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--grant-writable",
            &tmp_grant,
        ])
        .output()
        .unwrap();
    assert!(
        r_tmp.status.success(),
        "grant-rw /tmp failed: stderr={}",
        String::from_utf8_lossy(&r_tmp.stderr)
    );
    let out_tmp = String::from_utf8_lossy(&r_tmp.stdout);
    assert!(out_tmp.contains("/tmp:OK"), "expected /tmp:OK:\n{out_tmp}");
    assert!(grant_host.join("probe.txt").is_file());

    // 3) python with --grant <host>:/usr/local/lib must be cleanly refused (reserved runtime path).
    let lib_grant = format!("{}:/usr/local/lib", grant_host.display());
    let r_lib = Command::new(cli_bin())
        .args([
            "run",
            "--program",
            "python",
            "--catalog",
            manifest_path.to_str().unwrap(),
            "--store",
            store_dir.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--grant",
            &lib_grant,
        ])
        .output()
        .unwrap();
    assert_eq!(r_lib.status.code(), Some(1));
    assert!(
        String::from_utf8_lossy(&r_lib.stderr).contains("/usr/local/lib"),
        "expected /usr/local/lib refusal: {}",
        String::from_utf8_lossy(&r_lib.stderr)
    );

    // 4) perl with --grant <host>:/dev and --grant <host>:/usr/local must succeed without Exist collision.
    let dev_grant = format!("{}:/dev", grant_host.display());
    let usr_grant = format!("{}:/usr/local", grant_host.display());
    let r_perl = Command::new(cli_bin())
        .args([
            "run",
            "--program",
            "perl",
            "--catalog",
            manifest_path.to_str().unwrap(),
            "--store",
            store_dir.to_str().unwrap(),
            "--cache-dir",
            cache_dir.to_str().unwrap(),
            "--grant",
            &dev_grant,
            "--grant",
            &usr_grant,
        ])
        .output()
        .unwrap();
    assert!(
        r_perl.status.success(),
        "perl override grants failed: stderr={}",
        String::from_utf8_lossy(&r_perl.stderr)
    );
}

/// `--cwd` names the working directory: the guest is given `PWD`, a catalog guest enters it
/// and reads a relative name there, and a relative spelling is refused before anything runs.
#[test]
fn cwd_flag_sets_pwd_and_a_built_guest_reads_a_relative_name_there() {
    let tmp = TempDir::new().unwrap();
    let data = tmp.path().join("data");
    std::fs::create_dir_all(data.join("work")).unwrap();
    std::fs::write(data.join("work").join("data.txt"), b"abc\n").unwrap();
    let env_print = tmp.path().join("env_print.wasm");
    let wat_src = include_str!("../../../conformance/fixtures/env_print.wat");
    std::fs::write(&env_print, wat::parse_str(wat_src).unwrap()).unwrap();
    let grant = format!("{}:/data", data.display());

    let printed = Command::new(cli_bin())
        .args(["run", "--wasm", env_print.to_str().unwrap()])
        .args(["--grant", &grant, "--cwd", "/data/work"])
        .output()
        .unwrap();
    assert!(
        printed.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&printed.stderr)
    );
    assert_eq!(printed.stdout, b"PWD=/data/work\n");

    let relative = Command::new(cli_bin())
        .args(["run", "--wasm", env_print.to_str().unwrap()])
        .args(["--grant", &grant, "--cwd", "data/work"])
        .output()
        .unwrap();
    assert!(!relative.status.success());
    assert!(relative.stdout.is_empty());
    let why = String::from_utf8_lossy(&relative.stderr);
    assert!(why.contains("absolute"), "{why}");

    let utils =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../build/guests/wasiverse-utils.wasm");
    if !utils.is_file() {
        if std::env::var("WASIVERSE_REQUIRE_BUILT_GUESTS").as_deref() == Ok("1") {
            panic!(
                "not built: {}, and WASIVERSE_REQUIRE_BUILT_GUESTS is 1",
                utils.display()
            );
        }
        eprintln!(
            "not run: the relative read through --cwd, since {} is not built (guests/utils/build.sh builds it)",
            utils.display()
        );
        return;
    }
    let reversed = Command::new(cli_bin())
        .args(["run", "--wasm", utils.to_str().unwrap()])
        .args([
            "--grant",
            &grant,
            "--cwd",
            "/data/work",
            "--",
            "rev",
            "data.txt",
        ])
        .output()
        .unwrap();
    assert!(
        reversed.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&reversed.stderr)
    );
    assert_eq!(reversed.stdout, b"cba\n");
}
