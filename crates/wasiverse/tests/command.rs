#![forbid(unsafe_code)]
//! How the `wasiverse` command behaves at its edges: which stream its help goes to, its version
//! line, what it does with output nobody can read, and how a run fetches a program that is not
//! downloaded yet. Downloads are served by a loopback server that counts every request.

use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::thread;
use std::time::Duration;
use tempfile::TempDir;
use wasiverse_catalog::sha256_hex;

const SUBCOMMANDS: [&str; 7] = [
    "catalog", "manual", "download", "run", "compile", "verify", "packages",
];

fn bin() -> &'static str {
    env!("CARGO_BIN_EXE_wasiverse")
}

/// The command with no ambient store, cache, mirror or download switch from the test's own
/// environment.
fn cmd() -> Command {
    let mut c = Command::new(bin());
    for var in [
        "WASIVERSE_BASE_URL",
        "WASIVERSE_NO_DOWNLOAD",
        "WASIVERSE_STORE",
        "WASIVERSE_CACHE",
    ] {
        c.env_remove(var);
    }
    c.stdin(Stdio::null());
    c
}

fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

/// A module that writes `"hello\n"` to standard output and exits with `code`.
fn guest_wasm(code: u32) -> Vec<u8> {
    let src = format!(
        r#"(module
          (import "wasi_snapshot_preview1" "fd_write"
            (func $fd_write (param i32 i32 i32 i32) (result i32)))
          (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
          (memory (export "memory") 1)
          (data (i32.const 16) "hello\n")
          (func (export "_start")
            (i32.store (i32.const 0) (i32.const 16))
            (i32.store (i32.const 4) (i32.const 6))
            (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))
            (call $proc_exit (i32.const {code}))))"#
    );
    wat::parse_str(src).expect("valid wat")
}

/// A catalog of one program, `demo`, whose one file is `demo.wasm.zst`.
struct Demo {
    tmp: TempDir,
    manifest: PathBuf,
    asset: Vec<u8>,
    wasm_sha: String,
    asset_sha: String,
}

impl Demo {
    fn new() -> Self {
        Self::with_code(0)
    }

    /// A catalog whose `demo` prints a line and exits with `code`.
    fn with_code(code: u32) -> Self {
        let tmp = TempDir::new().unwrap();
        let wasm = guest_wasm(code);
        let asset = zstd::stream::encode_all(wasm.as_slice(), 3).unwrap();
        let wasm_sha = sha256_hex(&wasm);
        let asset_sha = sha256_hex(&asset);
        let manifest = tmp.path().join("manifest.toml");
        std::fs::write(
            &manifest,
            format!(
                r#"schema_version = 1
release_tag = "v9.9.9-test"
wasmtime_version = "51.0"
base_url = "https://example.invalid/releases/download"

[[programs]]
name = "demo"
aliases = []
tier = 1
version = "1.0.0"
license = "MIT"
exec_model = "command"
description = "A test guest"

[[programs.files]]
role = "plain"
local_path = "demo/demo.wasm"
asset_name = "demo.wasm.zst"
sha256 = "{wasm_sha}"
size_bytes = {wasm_len}
compressed_sha256 = "{asset_sha}"
compressed_size_bytes = {asset_len}
"#,
                wasm_len = wasm.len(),
                asset_len = asset.len(),
            ),
        )
        .unwrap();
        Self {
            tmp,
            manifest,
            asset,
            wasm_sha,
            asset_sha,
        }
    }

    fn store(&self) -> PathBuf {
        self.tmp.path().join("store")
    }

    fn routes(&self) -> BTreeMap<String, Vec<u8>> {
        BTreeMap::from([("/v9.9.9-test/demo.wasm.zst".to_string(), self.asset.clone())])
    }

    /// `wasiverse <subcommand> --catalog <m> --store <store> --cache-dir <tmp> <args…>`.
    fn cmd(&self, sub: &str, args: &[&str]) -> Command {
        let mut c = cmd();
        c.arg(sub);
        c.args(["--catalog", self.manifest.to_str().unwrap()]);
        c.args(["--store", self.store().to_str().unwrap()]);
        c.args([
            "--cache-dir",
            self.tmp.path().join("cache").to_str().unwrap(),
        ]);
        c.args(args);
        c
    }
}

/// A loopback HTTP server that counts requests and may wait before each answer.
struct Server {
    url: String,
    addr: std::net::SocketAddr,
    hits: Arc<AtomicUsize>,
    stop: Arc<AtomicBool>,
    join: Option<thread::JoinHandle<()>>,
}

impl Server {
    fn start(routes: BTreeMap<String, Vec<u8>>, delay: Duration) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let hits = Arc::new(AtomicUsize::new(0));
        let stop = Arc::new(AtomicBool::new(false));
        let (hits_c, stop_c) = (Arc::clone(&hits), Arc::clone(&stop));
        let routes = Arc::new(routes);
        let join = thread::spawn(move || {
            for stream in listener.incoming() {
                if stop_c.load(Ordering::Acquire) {
                    break;
                }
                let Ok(s) = stream else { break };
                hits_c.fetch_add(1, Ordering::AcqRel);
                let routes = Arc::clone(&routes);
                thread::spawn(move || answer(s, &routes, delay));
            }
        });
        Self {
            url: format!("http://{addr}"),
            addr,
            hits,
            stop,
            join: Some(join),
        }
    }

    fn hits(&self) -> usize {
        self.hits.load(Ordering::Acquire)
    }
}

fn answer(mut s: TcpStream, routes: &BTreeMap<String, Vec<u8>>, delay: Duration) {
    let mut buf = [0u8; 4096];
    let Ok(n) = s.read(&mut buf) else { return };
    let req = String::from_utf8_lossy(&buf[..n]).into_owned();
    let path = req
        .lines()
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .unwrap_or("/")
        .to_string();
    thread::sleep(delay);
    match routes.get(&path) {
        Some(body) => {
            let hdr = format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            );
            let _ = s.write_all(hdr.as_bytes());
            let _ = s.write_all(body);
        }
        None => {
            let _ = s.write_all(
                b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            );
        }
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        let _ = TcpStream::connect(self.addr);
        if let Some(j) = self.join.take() {
            let _ = j.join();
        }
    }
}

/// A loopback address nothing listens on.
fn dead_url() -> String {
    let l = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = l.local_addr().unwrap();
    drop(l);
    format!("http://{addr}")
}

fn has_temp_files(dir: &Path) -> bool {
    let mut stack = vec![dir.to_path_buf()];
    while let Some(cur) = stack.pop() {
        for ent in std::fs::read_dir(&cur).into_iter().flatten().flatten() {
            if ent.path().is_dir() {
                stack.push(ent.path());
            } else if ent.file_name().to_string_lossy().contains(".tmp.") {
                return true;
            }
        }
    }
    false
}

#[test]
fn no_help_text_names_the_switch_that_only_tests_use() {
    let mut shown = vec![cmd().arg("--help").output().unwrap()];
    for sub in SUBCOMMANDS {
        shown.push(cmd().args([sub, "--help"]).output().unwrap());
    }
    // A usage error prints the same text, so it is read too.
    shown.push(
        cmd()
            .args(["download", "--no-such-option"])
            .output()
            .unwrap(),
    );
    for out in shown {
        let all = format!("{}{}", text(&out.stdout), text(&out.stderr));
        assert!(!all.contains("test-catalog"), "{all}");
    }
}

/// A catalog of the caller's own may put compiled code into a cache only in a build made for
/// tests. The command a release ships is not one, so it does not know the switch at all.
#[cfg(not(feature = "test-switches"))]
#[test]
fn the_released_command_does_not_know_the_switch_that_lets_a_catalog_fill_a_cache() {
    let tmp = TempDir::new().unwrap();
    let catalog = tmp.path().join("catalog.toml");
    std::fs::write(&catalog, wasiverse::internal::built_in_catalog_toml()).unwrap();
    let cache = tmp.path().join("cache");
    let out = cmd()
        .args(["download", "python", "--catalog"])
        .arg(&catalog)
        .arg("--allow-test-catalog-modules")
        .arg("--cache-dir")
        .arg(&cache)
        .arg("--store")
        .arg(tmp.path().join("store"))
        // An empty folder to read from, so no build of the command makes a request.
        .arg("--from")
        .arg(tmp.path())
        .output()
        .unwrap();
    let err = text(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "{err}");
    assert!(
        err.contains("unknown option '--allow-test-catalog-modules' for download"),
        "{err}"
    );
    assert!(!cache.exists(), "nothing may be put in the cache");
}

#[test]
fn help_asked_for_goes_to_standard_output_and_a_usage_error_to_standard_error() {
    for args in [vec!["--help"], vec!["-h"], vec!["help"]] {
        let out = cmd().args(&args).output().unwrap();
        assert_eq!(out.status.code(), Some(0), "{args:?}");
        assert!(out.stderr.is_empty(), "{args:?}: {}", text(&out.stderr));
        let help = text(&out.stdout);
        for sub in SUBCOMMANDS {
            assert!(help.contains(&format!("\n    {sub} ")), "{sub} in:\n{help}");
        }
    }
    for sub in SUBCOMMANDS {
        let out = cmd().args([sub, "--help"]).output().unwrap();
        assert_eq!(out.status.code(), Some(0), "{sub}");
        assert!(out.stderr.is_empty(), "{sub}: {}", text(&out.stderr));
        assert!(text(&out.stdout).starts_with(&format!("Usage: wasiverse {sub}")));
    }
    let bare = cmd().output().unwrap();
    assert_eq!(bare.status.code(), Some(2));
    assert!(bare.stdout.is_empty());
    let asked = cmd().arg("--help").output().unwrap();
    assert_eq!(bare.stderr, asked.stdout);
    let unknown = cmd().arg("frobnicate").output().unwrap();
    assert_eq!(unknown.status.code(), Some(2));
    assert!(unknown.stdout.is_empty());
    assert!(text(&unknown.stderr).starts_with("error: unknown subcommand 'frobnicate'"));
}

#[test]
fn the_version_line_names_the_target_and_the_catalog() {
    let out = cmd().arg("--version").output().unwrap();
    assert_eq!(out.status.code(), Some(0));
    let line = text(&out.stdout);
    let want = format!(
        "wasiverse {} ({}; catalog wasiverse-v0.1.0)\n",
        env!("CARGO_PKG_VERSION"),
        target_triple()
    );
    assert_eq!(line, want);
}

fn target_triple() -> String {
    let rustc = std::env::var("RUSTC").unwrap_or_else(|_| "rustc".to_string());
    let out = Command::new(rustc).arg("-vV").output().unwrap();
    text(&out.stdout)
        .lines()
        .find_map(|l| l.strip_prefix("host: "))
        .unwrap()
        .to_string()
}

#[test]
fn words_after_a_module_go_to_the_guest_and_a_failed_write_is_reported() {
    let tmp = TempDir::new().unwrap();
    let wasm = tmp.path().join("seven.wasm");
    std::fs::write(&wasm, guest_wasm(7)).unwrap();
    let wasm = wasm.to_str().unwrap();

    let ok = cmd()
        .args(["run", "--wasm", wasm, "extra", "words"])
        .output()
        .unwrap();
    assert_eq!(ok.status.code(), Some(7), "{}", text(&ok.stderr));
    assert_eq!(ok.stdout, b"hello\n");

    #[cfg(target_os = "linux")]
    {
        let full = cmd()
            .args(["run", "--wasm", wasm])
            .stdout(std::fs::File::create("/dev/full").unwrap())
            .output()
            .unwrap();
        assert_eq!(full.status.code(), Some(1));
        let err = text(&full.stderr);
        assert!(
            err.starts_with("error: writing the program's output failed: ")
                && err.ends_with('\n')
                && err.lines().count() == 1,
            "{err}"
        );
    }

    #[cfg(unix)]
    {
        // The reader is gone before the guest writes a byte.
        let mut child = cmd()
            .args(["run", "--wasm", wasm])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        drop(child.stdout.take());
        let gone = child.wait_with_output().unwrap();
        assert_eq!(gone.status.code(), Some(1));
        assert!(gone.stderr.is_empty(), "{}", text(&gone.stderr));

        let closed = Command::new("sh")
            .args([
                "-c",
                "exec \"$0\" run --wasm \"$1\" >&- </dev/null",
                bin(),
                wasm,
            ])
            .env_remove("WASIVERSE_BASE_URL")
            .output()
            .unwrap();
        assert_eq!(closed.status.code(), Some(7), "{}", text(&closed.stderr));
    }
}

#[test]
fn a_run_fetches_a_missing_program_once_and_then_runs_it() {
    let demo = Demo::new();
    let server = Server::start(demo.routes(), Duration::ZERO);
    let out = demo
        .cmd("run", &["demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    assert_eq!(out.stdout, b"hello\n");
    let host = server.url.trim_start_matches("http://");
    let size = demo.asset.len();
    assert_eq!(
        text(&out.stderr),
        format!(
            "wasiverse: demo is not downloaded; fetching 1 file, {size} B from {host}\n\
             wasiverse: verified demo\n"
        )
    );
    assert_eq!(server.hits(), 1);

    let again = demo
        .cmd("run", &["demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    assert_eq!(again.status.code(), Some(0));
    assert!(again.stderr.is_empty(), "{}", text(&again.stderr));
    assert_eq!(server.hits(), 1);
}

/// A compiled module in the cache is run only as the program it was compiled from. One compiled
/// from another program and put under this program's name, by `compile --out` or by a copy, is
/// not loaded: the run compiles its own program afresh. That holds in a new cache and over an
/// entry the engine wrote itself.
#[test]
fn a_module_compiled_from_another_program_under_this_ones_name_is_not_run() {
    let demo = Demo::new();
    let folder = demo.tmp.path().join("release");
    std::fs::create_dir_all(&folder).unwrap();
    std::fs::write(folder.join("demo.wasm.zst"), &demo.asset).unwrap();
    let got = demo
        .cmd("download", &["demo", "--from", folder.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(got.status.code(), Some(0), "{}", text(&got.stderr));
    let other = demo.tmp.path().join("other.wasm");
    std::fs::write(&other, guest_wasm(7)).unwrap();
    let cache = demo.tmp.path().join("cache");

    let run = |want_compiled: u64| {
        let out = demo.cmd("run", &["--json", "demo"]).output().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&out.stdout)
            .unwrap_or_else(|e| panic!("{e}: {}{}", text(&out.stdout), text(&out.stderr)));
        assert_eq!(v["exit_code"], 0, "the run ran another program: {v}");
        assert_eq!(v["stdout"], "hello\n", "{v}");
        assert_eq!(v["stats"]["compiled"], want_compiled, "{v}");
    };
    // The name the run keeps demo's compiled module under, learned from a first run.
    run(1);
    let names: Vec<String> = std::fs::read_dir(&cache)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .filter(|n| n.ends_with(".cwasm"))
        .collect();
    assert_eq!(names.len(), 1, "{names:?}");
    let entry = cache.join(&names[0]);
    run(0);

    let compile_out = |out: &Path| {
        let done = cmd()
            .args(["compile", "--wasm", other.to_str().unwrap()])
            .args(["--out", out.to_str().unwrap()])
            .output()
            .unwrap();
        assert_eq!(done.status.code(), Some(0), "{}", text(&done.stderr));
    };
    // Over the entry the engine wrote.
    compile_out(&entry);
    run(1);
    run(0);
    // By a copy over that entry.
    let elsewhere = demo.tmp.path().join("other.cwasm");
    compile_out(&elsewhere);
    std::fs::copy(&elsewhere, &entry).unwrap();
    run(1);
    // Into a new cache, under the name the entry would have.
    std::fs::remove_dir_all(&cache).unwrap();
    std::fs::create_dir(&cache).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&cache, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    compile_out(&entry);
    run(1);
}

/// A compiled module is native code, so no file of the caller's enters a cache folder the command
/// knows: `--out` is refused there, by any spelling of the way, a link or `..` included, and
/// wherever the folder was named, by `--cache-dir` or by `WASIVERSE_CACHE`.
#[test]
fn compile_out_is_refused_in_a_cache_folder_by_any_spelling() {
    let tmp = tempfile::TempDir::new().unwrap();
    let wasm = tmp.path().join("other.wasm");
    std::fs::write(&wasm, guest_wasm(7)).unwrap();
    let cache = tmp.path().join("cache");
    std::fs::create_dir_all(cache.join("deeper")).unwrap();
    let elsewhere = tmp.path().join("elsewhere");
    std::fs::create_dir(&elsewhere).unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(&cache, tmp.path().join("link")).unwrap();
    let mut spellings = vec![
        cache.join("x.cwasm"),
        cache.join("deeper").join("x.cwasm"),
        elsewhere.join("..").join("cache").join("x.cwasm"),
        cache.join(".").join("x.cwasm"),
    ];
    if cfg!(unix) {
        spellings.push(tmp.path().join("link").join("x.cwasm"));
    }
    let compile = |out: &Path, named: &[&str], env: Option<&Path>| {
        let mut c = cmd();
        c.args(["compile", "--wasm", wasm.to_str().unwrap()])
            .args(["--out", out.to_str().unwrap()])
            .args(named);
        if let Some(dir) = env {
            c.env("WASIVERSE_CACHE", dir);
        }
        c.output().unwrap()
    };
    let by_option = ["--cache-dir", cache.to_str().unwrap()];
    for out in &spellings {
        for (named, env) in [(&by_option[..], None), (&[][..], Some(cache.as_path()))] {
            let got = compile(out, named, env);
            assert_eq!(
                got.status.code(),
                Some(2),
                "{}: {}",
                out.display(),
                text(&got.stderr)
            );
            assert!(
                text(&got.stderr).contains("is inside the compile cache"),
                "{}",
                text(&got.stderr)
            );
        }
    }
    let mut left: Vec<_> = walk_files(&cache);
    left.sort();
    assert!(left.is_empty(), "{left:?}");
    // Beside the cache, and in a folder that holds it, the file is written.
    for out in [elsewhere.join("x.cwasm"), tmp.path().join("x.cwasm")] {
        let got = compile(&out, &by_option, None);
        assert_eq!(got.status.code(), Some(0), "{}", text(&got.stderr));
        assert!(out.is_file());
    }
}

/// A cache folder that does not exist yet is refused by the same rule: `--out` may not make it.
/// Its nearest existing folder is compared by identity, and the rest of the way by name.
#[test]
fn compile_out_is_refused_in_a_cache_folder_not_made_yet() {
    let tmp = tempfile::TempDir::new().unwrap();
    let wasm = tmp.path().join("other.wasm");
    std::fs::write(&wasm, guest_wasm(7)).unwrap();
    let cache = tmp.path().join("new").join("cache");
    let elsewhere = tmp.path().join("elsewhere");
    std::fs::create_dir(&elsewhere).unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(tmp.path(), elsewhere.join("link")).unwrap();
    let mut spellings = vec![
        cache.join("x.cwasm"),
        cache.join("deeper").join("x.cwasm"),
        elsewhere
            .join("..")
            .join("new")
            .join("cache")
            .join("x.cwasm"),
    ];
    if cfg!(unix) {
        spellings.push(
            elsewhere
                .join("link")
                .join("new")
                .join("cache")
                .join("x.cwasm"),
        );
    }
    if cfg!(any(target_os = "macos", windows)) {
        spellings.push(tmp.path().join("NEW").join("Cache").join("x.cwasm"));
    }
    let compile = |out: &Path, named: &[&str], env: Option<&Path>| {
        let mut c = cmd();
        c.args(["compile", "--wasm", wasm.to_str().unwrap()])
            .args(["--out", out.to_str().unwrap()])
            .args(named);
        if let Some(dir) = env {
            c.env("WASIVERSE_CACHE", dir);
        }
        c.output().unwrap()
    };
    let by_option = ["--cache-dir", cache.to_str().unwrap()];
    for out in &spellings {
        for (named, env) in [(&by_option[..], None), (&[][..], Some(cache.as_path()))] {
            let got = compile(out, named, env);
            assert_eq!(
                got.status.code(),
                Some(2),
                "{}: {}",
                out.display(),
                text(&got.stderr)
            );
            assert!(
                text(&got.stderr).contains("is inside the compile cache"),
                "{}",
                text(&got.stderr)
            );
        }
    }
    assert!(!tmp.path().join("new").exists());
    // A folder beside the cache, not made yet either, is written.
    let beside = tmp.path().join("new").join("other").join("x.cwasm");
    let got = compile(&beside, &by_option, None);
    assert_eq!(got.status.code(), Some(0), "{}", text(&got.stderr));
    assert!(beside.is_file());
    assert!(!cache.exists());
}

fn walk_files(dir: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    for e in std::fs::read_dir(dir).unwrap() {
        let p = e.unwrap().path();
        if p.is_dir() {
            found.extend(walk_files(&p));
        } else {
            found.push(p);
        }
    }
    found
}

/// Run `demo` with `cache` as the cache and `extra` before the program's name, and return the
/// JSON it prints with what it said on standard error.
fn run_demo(demo: &Demo, cache: &Path, extra: &[&str]) -> (serde_json::Value, String) {
    let out = cmd()
        .args(["run", "--json"])
        .args(["--catalog", demo.manifest.to_str().unwrap()])
        .args(["--store", demo.store().to_str().unwrap()])
        .args(["--cache-dir", cache.to_str().unwrap()])
        .args(extra)
        .arg("demo")
        .output()
        .unwrap();
    let v: serde_json::Value = serde_json::from_slice(&out.stdout)
        .unwrap_or_else(|e| panic!("{e}: {}{}", text(&out.stdout), text(&out.stderr)));
    (v, text(&out.stderr))
}

/// Download `demo` into its store from a release folder of its own.
fn download_demo(demo: &Demo) {
    let folder = demo.tmp.path().join("release");
    std::fs::create_dir_all(&folder).unwrap();
    std::fs::write(folder.join("demo.wasm.zst"), &demo.asset).unwrap();
    let got = demo
        .cmd("download", &["demo", "--from", folder.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(got.status.code(), Some(0), "{}", text(&got.stderr));
}

/// The names of the one compiled entry in `cache` and of its record.
fn entry_and_record(cache: &Path) -> (String, String) {
    let entry = std::fs::read_dir(cache)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .find(|n| n.ends_with(".cwasm"))
        .unwrap();
    let record = format!("{entry}.blake3");
    (entry, record)
}

/// A new private folder at `to` holding a copy of `names` from `from`, each keeping its mode,
/// as `cp -p`, an archive, and an image's layer do.
fn copy_cache(from: &Path, to: &Path, names: &[&String]) {
    std::fs::create_dir(to).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(to, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    for name in names {
        std::fs::copy(from.join(name), to.join(name)).unwrap();
    }
}

fn stamp_in(cache: &Path, record_name: &str) -> String {
    let record = std::fs::read_to_string(cache.join(record_name)).unwrap();
    record
        .split_whitespace()
        .find(|t| t.starts_with("file="))
        .unwrap()
        .to_string()
}

/// A cache filled in one place and copied to another, as an image built once and run in a new
/// container, is not loaded by default: its record came with the copy, so it vouches for
/// nothing. The program is compiled again, the run says why on standard error, and the entry is
/// written anew. With `--trust-copied-cache`, each entry is checked against the digest its
/// record holds, used when it matches, and its record written again, so the next run trusts it
/// without reading it. An entry whose bytes changed, or whose record names another program, is
/// compiled again even then. A trusted copy the run may not write is used all the same.
#[test]
fn a_copied_cache_is_compiled_again_unless_the_caller_trusts_it() {
    let demo = Demo::new();
    download_demo(&demo);
    let first = demo.tmp.path().join("cache");
    let run_in = |cache: &Path, extra: &[&str], want_compiled: u64| -> String {
        let (v, said) = run_demo(&demo, cache, extra);
        assert_eq!(v["exit_code"], 0, "{v}");
        assert_eq!(v["stats"]["compiled"], want_compiled, "{v} {said}");
        said
    };
    let trust: &[&str] = &["--trust-copied-cache"];
    run_in(&first, &[], 1);
    let (entry_name, record_name) = entry_and_record(&first);
    let n = std::cell::Cell::new(0);
    let copy = |change: &dyn Fn(&Path)| -> PathBuf {
        n.set(n.get() + 1);
        let to = demo.tmp.path().join(format!("copy-{}", n.get()));
        copy_cache(&first, &to, &[&entry_name, &record_name]);
        change(&to);
        to
    };

    // By default: compiled again, with one line that says why, and written anew.
    let plain = copy(&|_| {});
    let said = run_in(&plain, &[], 1);
    assert!(
        said.contains("a copied cache is used only when the caller trusts it"),
        "{said}"
    );
    assert_eq!(run_in(&plain, &[], 0), "");

    // Trusted: used without a compile or a word, and its record now names the copy.
    let copied = copy(&|_| {});
    let before = stamp_in(&copied, &record_name);
    assert_eq!(run_in(&copied, trust, 0), "");
    assert_ne!(
        stamp_in(&copied, &record_name),
        before,
        "the record was not written again"
    );
    assert_eq!(run_in(&copied, &[], 0), "");

    // Trusted, with one byte of the compiled program changed: compiled again.
    let flipped = copy(&|to| {
        let path = to.join(&entry_name);
        let mut bytes = std::fs::read(&path).unwrap();
        let at = bytes.len() / 2;
        bytes[at] ^= 0x01;
        std::fs::write(&path, bytes).unwrap();
    });
    let said = run_in(&flipped, trust, 1);
    assert!(said.contains("not the bytes its record names"), "{said}");
    run_in(&flipped, trust, 0);

    // Trusted, with a record that names another program: compiled again.
    let other = copy(&|to| {
        let path = to.join(&record_name);
        let record = std::fs::read_to_string(&path).unwrap();
        let source = record
            .split_whitespace()
            .find(|t| t.starts_with("source="))
            .unwrap();
        std::fs::write(
            &path,
            record.replace(source, &format!("source={}", "0".repeat(64))),
        )
        .unwrap();
    });
    let said = run_in(&other, trust, 1);
    assert!(said.contains("compiled from another program"), "{said}");

    // A trusted copy the run may not write, as an image's layer: used every time, and left as
    // it was.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let frozen = copy(&|_| {});
        let before = stamp_in(&frozen, &record_name);
        std::fs::set_permissions(&frozen, std::fs::Permissions::from_mode(0o500)).unwrap();
        assert_eq!(run_in(&frozen, trust, 0), "");
        assert_eq!(run_in(&frozen, trust, 0), "");
        assert_eq!(stamp_in(&frozen, &record_name), before);
        std::fs::set_permissions(&frozen, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
}

/// A cache someone else made can hold any native code under a program's name, with a record
/// that agrees with it. Made with nothing but this command: another program compiled into a
/// cache of its own, its entry renamed to `demo`'s name, and its record told it came from
/// `demo`. Copied in, it does not run by default; `demo` is compiled and runs. A caller who
/// trusts copied caches gets what the copy holds, which is why the switch says trust.
#[test]
fn a_poisoned_copied_cache_does_not_run_by_default() {
    let victim = Demo::new();
    download_demo(&victim);
    let attacker = Demo::with_code(7);
    download_demo(&attacker);
    let made = attacker.tmp.path().join("made");
    let (v, said) = run_demo(&attacker, &made, &[]);
    assert_eq!(v["exit_code"], 7, "{v} {said}");
    let (their_entry, their_record) = entry_and_record(&made);
    let ours = victim.wasm_sha[..32].to_string() + &their_entry[32..];
    let poison = attacker.tmp.path().join("poison");
    copy_cache(&made, &poison, &[&their_entry, &their_record]);
    std::fs::rename(poison.join(&their_entry), poison.join(&ours)).unwrap();
    let record = std::fs::read_to_string(poison.join(&their_record)).unwrap();
    std::fs::remove_file(poison.join(&their_record)).unwrap();
    let ours_record = format!("{ours}.blake3");
    std::fs::write(
        poison.join(&ours_record),
        record.replace(&attacker.wasm_sha, &victim.wasm_sha),
    )
    .unwrap();
    // The record keeps the mode the engine gives its files, so the folder's own check passes.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::Permissions::from_mode(0o600);
        std::fs::set_permissions(poison.join(&ours_record), mode).unwrap();
    }
    let names = [&ours, &ours_record];

    let copied = victim.tmp.path().join("copied");
    copy_cache(&poison, &copied, &names);
    let (v, said) = run_demo(&victim, &copied, &[]);
    assert_eq!(v["exit_code"], 0, "the copy's code ran: {v} {said}");
    assert_eq!(v["stats"]["compiled"], 1, "{v}");
    let (v, _) = run_demo(&victim, &copied, &[]);
    assert_eq!(v["exit_code"], 0, "{v}");

    let trusted = victim.tmp.path().join("trusted");
    copy_cache(&poison, &trusted, &names);
    let (v, said) = run_demo(&victim, &trusted, &["--trust-copied-cache"]);
    assert_eq!(v["exit_code"], 7, "{v} {said}");
    assert_eq!(v["stats"]["compiled"], 0, "{v}");
}

/// Four runs at once over a freshly copied cache they trust each load it, and the record they
/// race to write again ends whole. Beside it is the lock file they write it under, and no other
/// file of theirs.
#[test]
fn four_runs_at_once_over_a_trusted_copy_each_load_it() {
    let demo = Demo::new();
    download_demo(&demo);
    let first = demo.tmp.path().join("cache");
    let (v, _) = run_demo(&demo, &first, &[]);
    assert_eq!(v["stats"]["compiled"], 1, "{v}");
    let (entry_name, record_name) = entry_and_record(&first);
    let copied = demo.tmp.path().join("copied");
    copy_cache(&first, &copied, &[&entry_name, &record_name]);
    let runs: Vec<_> = (0..4)
        .map(|_| {
            cmd()
                .args(["run", "--json", "--trust-copied-cache"])
                .args(["--catalog", demo.manifest.to_str().unwrap()])
                .args(["--store", demo.store().to_str().unwrap()])
                .args(["--cache-dir", copied.to_str().unwrap()])
                .arg("demo")
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .unwrap()
        })
        .collect();
    for run in runs {
        let out = run.wait_with_output().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&out.stdout)
            .unwrap_or_else(|e| panic!("{e}: {}{}", text(&out.stdout), text(&out.stderr)));
        assert_eq!(v["exit_code"], 0, "{v}");
        assert_eq!(v["stats"]["compiled"], 0, "{v} {}", text(&out.stderr));
        assert_eq!(text(&out.stderr), "");
    }
    let record = std::fs::read_to_string(copied.join(&record_name)).unwrap();
    assert_eq!(record.split_whitespace().count(), 4, "{record:?}");
    assert!(record.ends_with('\n'), "{record:?}");
    let mut left: Vec<String> = std::fs::read_dir(&copied)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    left.sort();
    let mut want = vec![entry_name, record_name, "wasiverse-cache.lock".to_string()];
    want.sort();
    assert_eq!(left, want);
}

/// An entry written before records named their program, or with no record at all, is compiled
/// again without a word: the run says nothing, and the entry it writes in its place has a record.
#[test]
fn an_entry_with_no_record_of_its_program_is_compiled_again_quietly() {
    let demo = Demo::new();
    let folder = demo.tmp.path().join("release");
    std::fs::create_dir_all(&folder).unwrap();
    std::fs::write(folder.join("demo.wasm.zst"), &demo.asset).unwrap();
    let got = demo
        .cmd("download", &["demo", "--from", folder.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(got.status.code(), Some(0), "{}", text(&got.stderr));
    let cache = demo.tmp.path().join("cache");
    let run = |want_compiled: u64| {
        let out = demo.cmd("run", &["--json", "demo"]).output().unwrap();
        let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        assert_eq!(v["exit_code"], 0, "{v}");
        assert_eq!(v["stats"]["compiled"], want_compiled, "{v}");
        assert!(out.stderr.is_empty(), "{}", text(&out.stderr));
    };
    run(1);
    let record = std::fs::read_dir(&cache)
        .unwrap()
        .map(|e| e.unwrap().path())
        .find(|p| p.to_string_lossy().ends_with(".cwasm.blake3"))
        .unwrap();
    let body = std::fs::read_to_string(&record).unwrap();
    let old: Vec<&str> = body.split_whitespace().take(2).collect();
    std::fs::write(&record, format!("{}\n", old.join(" "))).unwrap();
    run(1);
    run(0);
    std::fs::remove_file(&record).unwrap();
    run(1);
    run(0);
}

/// A compiled module is loaded as code, so the cache folder must be its owner's alone. One that
/// others may read or write is not used, and the command says so once on each call, in one
/// line, while the run itself goes on.
#[cfg(unix)]
#[test]
fn a_cache_folder_others_can_open_is_not_used_and_the_command_says_so_once() {
    use std::os::unix::fs::PermissionsExt;
    let demo = Demo::new();
    let cache = demo.tmp.path().join("cache");
    std::fs::create_dir(&cache).unwrap();
    std::fs::set_permissions(&cache, std::fs::Permissions::from_mode(0o755)).unwrap();
    let server = Server::start(demo.routes(), Duration::ZERO);
    demo.cmd("download", &["demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    for _ in 0..2 {
        let out = demo.cmd("run", &["demo"]).output().unwrap();
        assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
        assert_eq!(out.stdout, b"hello\n");
        let err = text(&out.stderr);
        assert_eq!(err.lines().count(), 1, "{err}");
        assert!(err.starts_with("wasiverse: warning: "), "{err}");
        assert!(err.contains(&format!("'{}'", cache.display())), "{err}");
        assert!(err.contains("0700"), "{err}");
    }
    assert_eq!(std::fs::read_dir(&cache).unwrap().count(), 0);
}

#[test]
fn a_run_that_may_not_or_cannot_fetch_says_how_and_exits_3() {
    let demo = Demo::new();
    let server = Server::start(demo.routes(), Duration::ZERO);
    let flag = demo
        .cmd("run", &["--no-download", "demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    let var = demo
        .cmd("run", &["demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .env("WASIVERSE_NO_DOWNLOAD", "1")
        .output()
        .unwrap();
    for out in [&flag, &var] {
        assert_eq!(out.status.code(), Some(3));
        assert!(out.stdout.is_empty());
        assert_eq!(
            text(&out.stderr),
            "error: demo is not downloaded and could not be fetched (downloads are turned off); \
             run 'wasiverse download demo', or 'wasiverse download --from <folder> demo' without a network\n"
        );
    }
    assert_eq!(server.hits(), 0);

    let dead = dead_url();
    let down = demo
        .cmd("run", &["demo"])
        .env("WASIVERSE_BASE_URL", &dead)
        .output()
        .unwrap();
    assert_eq!(down.status.code(), Some(3));
    let err = text(&down.stderr);
    let mut lines = err.lines();
    assert!(
        lines
            .next()
            .unwrap()
            .starts_with("wasiverse: demo is not downloaded; fetching 1 file, ")
    );
    let last = lines.next().unwrap();
    assert!(
        last.starts_with("error: demo is not downloaded and could not be fetched (")
            && last.ends_with(
                "); run 'wasiverse download demo', or 'wasiverse download --from <folder> demo' without a network"
            ),
        "{err}"
    );
    assert!(!has_temp_files(&demo.store()));
}

/// A download that cannot reach its file, from a folder that lacks it, a loopback port nothing
/// listens on, or a server that answers 404, says so in the library's words once, naming the
/// file, and exits 1, the status of a failure that is not the caller's argument.
#[test]
fn a_download_that_cannot_reach_its_file_says_so_and_exits_1() {
    let demo = Demo::new();
    let empty = demo.tmp.path().join("empty");
    std::fs::create_dir_all(&empty).unwrap();
    let dead = dead_url();
    let from_folder = demo
        .cmd("download", &["demo", "--from", empty.to_str().unwrap()])
        .output()
        .unwrap();
    let from_dead = demo
        .cmd("download", &["demo", "--base-url", &dead])
        .output()
        .unwrap();
    let empty_server = Server::start(BTreeMap::new(), Duration::ZERO);
    let not_found = demo
        .cmd("download", &["demo", "--base-url", &empty_server.url])
        .output()
        .unwrap();
    assert!(
        text(&not_found.stderr).contains("404"),
        "{}",
        text(&not_found.stderr)
    );
    for out in [&from_folder, &from_dead, &not_found] {
        assert_eq!(out.status.code(), Some(1));
        assert!(out.stdout.is_empty());
        let err = text(&out.stderr);
        assert!(
            err.starts_with("error: downloading demo failed: ") && err.ends_with('\n'),
            "{err}"
        );
        assert!(err.contains("'demo.wasm.zst'"), "{err}");
        assert!(!err.contains("download 'demo' failed"), "{err}");
    }
    assert!(!has_temp_files(&demo.store()));
}

#[test]
fn download_from_a_folder_opens_no_socket_and_refuses_a_changed_byte() {
    let demo = Demo::new();
    let server = Server::start(demo.routes(), Duration::ZERO);
    let folder = demo.tmp.path().join("release");
    std::fs::create_dir_all(&folder).unwrap();
    std::fs::write(folder.join("demo.wasm.zst"), &demo.asset).unwrap();

    let ok = demo
        .cmd("download", &["demo", "--from", folder.to_str().unwrap()])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    assert_eq!(ok.status.code(), Some(0), "{}", text(&ok.stderr));
    assert_eq!(text(&ok.stdout), "verified demo\n");
    assert_eq!(
        std::fs::read(demo.store().join("v9.9.9-test/demo/demo.wasm"))
            .map(|b| sha256_hex(&b))
            .unwrap(),
        demo.wasm_sha
    );

    let other = Demo::new();
    let mut changed = other.asset.clone();
    let last = changed.len() - 1;
    changed[last] ^= 0x01;
    std::fs::write(folder.join("demo.wasm.zst"), &changed).unwrap();
    let bad = other
        .cmd("download", &["demo", "--from", folder.to_str().unwrap()])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    assert_eq!(bad.status.code(), Some(1));
    let err = text(&bad.stderr);
    assert!(
        err.contains(&other.asset_sha) && err.contains(&sha256_hex(&changed)),
        "{err}"
    );
    assert!(!other.store().join("v9.9.9-test/demo/demo.wasm").exists());
    assert!(!has_temp_files(&other.store()));
    assert_eq!(server.hits(), 0);
}

#[test]
fn the_mirror_variable_serves_a_download_and_must_be_https_or_loopback() {
    let demo = Demo::new();
    let server = Server::start(demo.routes(), Duration::ZERO);
    let ok = demo
        .cmd("download", &["demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    assert_eq!(ok.status.code(), Some(0), "{}", text(&ok.stderr));
    assert_eq!(server.hits(), 1);

    let other = Demo::new();
    let refused = other
        .cmd("download", &["demo"])
        .env("WASIVERSE_BASE_URL", "http://example.com/mirror")
        .output()
        .unwrap();
    assert_eq!(refused.status.code(), Some(1));
    let err = text(&refused.stderr);
    assert!(
        err.contains("refusing a download URL that is not HTTPS: 'http://example.com/mirror'")
            && err.contains("$WASIVERSE_BASE_URL"),
        "{err}"
    );
}

#[test]
fn two_downloads_at_once_both_end_with_the_pinned_file() {
    let demo = Demo::new();
    let server = Server::start(demo.routes(), Duration::from_millis(300));
    let spawn = || {
        demo.cmd("download", &["demo"])
            .env("WASIVERSE_BASE_URL", &server.url)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap()
    };
    let (a, b) = (spawn(), spawn());
    let outs: Vec<Output> = [a, b]
        .into_iter()
        .map(|c| c.wait_with_output().unwrap())
        .collect();
    for out in &outs {
        assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    }
    let bytes = std::fs::read(demo.store().join("v9.9.9-test/demo/demo.wasm")).unwrap();
    assert_eq!(sha256_hex(&bytes), demo.wasm_sha);
    assert!(!has_temp_files(&demo.store()));
    assert!(server.hits() <= 2);
}

#[test]
fn packages_takes_the_program_and_refuses_one_with_no_listing() {
    let usage =
        "Usage: wasiverse packages <program> [--json] [--store <path>] [--catalog <path>]\n";
    let bare = cmd().arg("packages").output().unwrap();
    assert_eq!(bare.status.code(), Some(2));
    assert!(bare.stdout.is_empty());
    assert_eq!(text(&bare.stderr), usage);
    let options_alone = cmd().args(["packages", "--json"]).output().unwrap();
    assert_eq!(options_alone.status.code(), Some(2));
    assert_eq!(text(&options_alone.stderr), usage);

    for name in ["jq", "node"] {
        let out = cmd().args(["packages", name]).output().unwrap();
        assert_eq!(out.status.code(), Some(2), "{name}");
        assert!(out.stdout.is_empty());
        assert_eq!(
            text(&out.stderr),
            format!("error: '{name}' has no package listing; only 'python' has one today\n")
        );
    }
    let unknown = cmd().args(["packages", "nope"]).output().unwrap();
    assert_eq!(unknown.status.code(), Some(2));
    let err = text(&unknown.stderr);
    assert!(
        err.starts_with("error: unknown name 'nope'; known names: "),
        "{err}"
    );
    assert!(err.contains(", python, python3, "), "{err}");

    let two = cmd().args(["packages", "python", "jq"]).output().unwrap();
    assert_eq!(two.status.code(), Some(2));
    assert_eq!(
        text(&two.stderr),
        format!("error: unexpected argument 'jq' for packages\n{usage}")
    );

    // Python and its alias reach the store, which is empty here, wherever the options stand.
    let empty = TempDir::new().unwrap();
    let dir = empty.path().to_str().unwrap();
    for args in [
        vec!["packages", "python", "--store", dir],
        vec!["packages", "--json", "--store", dir, "python3"],
    ] {
        let out = cmd().args(&args).output().unwrap();
        assert_eq!(
            out.status.code(),
            Some(3),
            "{args:?}: {}",
            text(&out.stderr)
        );
        assert!(
            text(&out.stderr).starts_with("error: Python's files are not downloaded; run "),
            "{args:?}: {}",
            text(&out.stderr)
        );
    }
}

/// A changed or missing file in the store fails `verify`, and the line names the file it
/// checked, not the release's compressed asset it came from.
#[test]
fn verify_names_the_file_it_checked() {
    let demo = Demo::new();
    let server = Server::start(demo.routes(), Duration::ZERO);
    let got = demo
        .cmd("download", &["demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    assert_eq!(got.status.code(), Some(0), "{}", text(&got.stderr));
    let file = demo
        .store()
        .join("v9.9.9-test")
        .join("demo")
        .join("demo.wasm");
    let mut bytes = std::fs::read(&file).unwrap();
    bytes[0] ^= 1;
    std::fs::write(&file, bytes).unwrap();

    let out = demo
        .cmd("verify", &["--programs", "demo"])
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(1));
    let err = text(&out.stderr);
    assert!(err.starts_with("FAIL: program demo: "), "{err}");
    // The catalog names the file with a forward slash, which Windows shows as written.
    let shown = |path: &Path| path.display().to_string().replace('\\', "/");
    let named = format!(
        "SHA-256 mismatch for '{}': expected {}, got ",
        shown(&file),
        demo.wasm_sha
    );
    assert!(err.replace('\\', "/").contains(&named), "{err}");
    assert!(!err.contains("demo.wasm.zst"), "{err}");

    std::fs::remove_file(&file).unwrap();
    let out = demo
        .cmd("verify", &["--programs", "demo"])
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(1));
    let err = text(&out.stderr);
    let named = format!("missing file '{}': ", shown(&file));
    assert!(err.replace('\\', "/").contains(&named), "{err}");
    assert!(!err.contains("demo.wasm.zst"), "{err}");
}

/// A cache entry copied to a new folder has a stale stamp: `verify --cache` lists it as a copy
/// used only when the caller trusts copies, does not count it as verified, and exits 0 since a
/// copied cache is a supported setup. The same folder in place reports verified with no copies,
/// and tampered bytes in a copy still fail with exit 1.
#[test]
fn verify_cache_tells_a_copy_from_an_entry_written_in_place() {
    let demo = Demo::new();
    download_demo(&demo);
    let in_place = demo.tmp.path().join("cache-in-place");
    let (v, said) = run_demo(&demo, &in_place, &[]);
    assert_eq!(v["exit_code"], 0, "{v} {said}");
    let (entry_name, record_name) = entry_and_record(&in_place);

    let verify = |cache: &Path, extra: &[&str]| {
        cmd()
            .args(["verify", "--cache", "--cache-dir"])
            .arg(cache)
            .args(extra)
            .output()
            .unwrap()
    };

    // In place: verified with sidecar, no copies.
    let out = verify(&in_place, &["--json"]);
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    let rep: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(rep["ok"], true, "{rep}");
    assert_eq!(rep["cache"]["ok"], true, "{rep}");
    assert_eq!(rep["cache"]["total_files"], 1, "{rep}");
    assert_eq!(rep["cache"]["verified_with_sidecar"], 1, "{rep}");
    assert_eq!(rep["cache"]["copied"], serde_json::json!([]), "{rep}");
    assert_eq!(rep["cache"]["missing_sidecar"], 0, "{rep}");
    assert_eq!(rep["cache"]["corrupted"], serde_json::json!([]), "{rep}");

    let out_text = verify(&in_place, &[]);
    assert_eq!(
        out_text.status.code(),
        Some(0),
        "{}",
        text(&out_text.stderr)
    );
    let stdout_in_place = text(&out_text.stdout);
    assert!(
        stdout_in_place.contains("1 verified with sidecar"),
        "{stdout_in_place}"
    );
    assert!(!stdout_in_place.contains(&entry_name), "{stdout_in_place}");

    // Copied to a new folder: bytes still match the digest, stamp is stale.
    let copied = demo.tmp.path().join("cache-copied");
    copy_cache(&in_place, &copied, &[&entry_name, &record_name]);

    let out = verify(&copied, &["--json"]);
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    let rep: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(rep["ok"], true, "{rep}");
    assert_eq!(rep["cache"]["ok"], true, "{rep}");
    assert_eq!(rep["cache"]["total_files"], 1, "{rep}");
    assert_eq!(rep["cache"]["verified_with_sidecar"], 0, "{rep}");
    assert_eq!(
        rep["cache"]["copied"],
        serde_json::json!([entry_name]),
        "{rep}"
    );
    assert_eq!(rep["cache"]["missing_sidecar"], 0, "{rep}");
    assert_eq!(rep["cache"]["corrupted"], serde_json::json!([]), "{rep}");

    let out_text = verify(&copied, &[]);
    assert_eq!(
        out_text.status.code(),
        Some(0),
        "{}",
        text(&out_text.stderr)
    );
    let stdout_copied = text(&out_text.stdout);
    assert!(
        stdout_copied.contains("0 verified with sidecar"),
        "{stdout_copied}"
    );
    assert!(stdout_copied.contains("1 copied"), "{stdout_copied}");
    assert!(
        stdout_copied.contains("compiles these again"),
        "{stdout_copied}"
    );
    assert!(stdout_copied.contains("trusts copies"), "{stdout_copied}");
    assert!(stdout_copied.contains(&entry_name), "{stdout_copied}");

    // Tampered bytes in a copied folder fail as corrupted, never as a clean copy.
    let tampered = demo.tmp.path().join("cache-tampered");
    copy_cache(&in_place, &tampered, &[&entry_name, &record_name]);
    let target = tampered.join(&entry_name);
    let mut bytes = std::fs::read(&target).unwrap();
    bytes[0] ^= 0xff;
    std::fs::write(&target, bytes).unwrap();
    let out = verify(&tampered, &["--json"]);
    assert_eq!(out.status.code(), Some(1), "{}", text(&out.stdout));
    let rep: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(rep["ok"], false, "{rep}");
    assert_eq!(rep["cache"]["verified_with_sidecar"], 0, "{rep}");
    assert_eq!(rep["cache"]["copied"], serde_json::json!([]), "{rep}");
    assert_eq!(
        rep["cache"]["corrupted"].as_array().unwrap().len(),
        1,
        "{rep}"
    );

    // Crafted record whose `source=` has a multi-byte character across byte 32 exits 1 as
    // corrupted rather than panicking.
    let crafted = demo.tmp.path().join("cache-crafted-source");
    copy_cache(&in_place, &crafted, &[&entry_name, &record_name]);
    let rec_path = crafted.join(&record_name);
    let rec_text = std::fs::read_to_string(&rec_path).unwrap();
    let multibyte = format!("source={}é{}", "a".repeat(31), "b".repeat(31));
    let rewritten = rec_text
        .split_whitespace()
        .map(|tok| {
            if tok.starts_with("source=") {
                multibyte.as_str()
            } else {
                tok
            }
        })
        .collect::<Vec<_>>()
        .join(" ");
    std::fs::write(&rec_path, format!("{rewritten}\n")).unwrap();
    let out = verify(&crafted, &["--json"]);
    assert_eq!(out.status.code(), Some(1), "{}", text(&out.stderr));
    let rep: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(rep["ok"], false, "{rep}");
    assert_eq!(rep["cache"]["verified_with_sidecar"], 0, "{rep}");
    assert_eq!(rep["cache"]["copied"], serde_json::json!([]), "{rep}");
    assert_eq!(
        rep["cache"]["corrupted"].as_array().unwrap().len(),
        1,
        "{rep}"
    );

    // Help mentions copied entries and when they are used.
    let help = cmd().args(["verify", "--help"]).output().unwrap();
    assert_eq!(help.status.code(), Some(0));
    let help_text = text(&help.stdout);
    assert!(help_text.contains("copied"), "{help_text}");
    assert!(help_text.contains("compiles it again"), "{help_text}");
    assert!(help_text.contains("trusts copies"), "{help_text}");
}

/// `--env` gives the program exactly the variables it names, and nothing of the command's own
/// environment; `--entrypoint` starts a module at the export it names.
#[test]
fn env_names_every_variable_the_program_sees_and_entrypoint_names_where_it_starts() {
    let tmp = TempDir::new().unwrap();
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../conformance/fixtures");
    let env_print = tmp.path().join("env_print.wasm");
    let wat = std::fs::read_to_string(fixtures.join("env_print.wat")).unwrap();
    std::fs::write(&env_print, wat::parse_str(wat).unwrap()).unwrap();
    let out = cmd()
        .env("WASIVERSE_LEAK_CHECK", "from-the-host")
        .args(["run", "--env", "A=1", "--env", "B=two=2", "--wasm"])
        .arg(&env_print)
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    assert_eq!(text(&out.stdout), "A=1\nB=two=2\n");
    let bad = cmd()
        .args(["run", "--env", "NOEQUALS", "--wasm"])
        .arg(&env_print)
        .output()
        .unwrap();
    assert_eq!(bad.status.code(), Some(2), "{}", text(&bad.stderr));
    assert!(text(&bad.stderr).contains("--env"), "{}", text(&bad.stderr));

    let greet = tmp.path().join("greet.wasm");
    let src = r#"(module
      (import "wasi_snapshot_preview1" "fd_write"
        (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 16) "greet\n")
      (func (export "_start"))
      (func (export "greet")
        (i32.store (i32.const 0) (i32.const 16))
        (i32.store (i32.const 4) (i32.const 6))
        (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))))"#;
    std::fs::write(&greet, wat::parse_str(src).unwrap()).unwrap();
    let out = cmd()
        .args(["run", "--entrypoint", "greet", "--wasm"])
        .arg(&greet)
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    assert_eq!(out.stdout, b"greet\n");
}

/// `--root` gives the program a host folder as `/`, writable: the program reads a file there and
/// creates another, which the host folder then holds.
#[test]
fn root_gives_the_program_a_host_folder_as_slash_that_it_may_write() {
    let tmp = TempDir::new().unwrap();
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../conformance/fixtures");
    let fs_roundtrip = tmp.path().join("fs_roundtrip.wasm");
    let wat = std::fs::read_to_string(fixtures.join("fs_roundtrip.wat")).unwrap();
    std::fs::write(&fs_roundtrip, wat::parse_str(wat).unwrap()).unwrap();
    let folder = tmp.path().join("root");
    std::fs::create_dir(&folder).unwrap();
    std::fs::write(folder.join("hello.txt"), b"data-from-root").unwrap();

    let help = cmd().args(["run", "--help"]).output().unwrap();
    assert!(
        text(&help.stdout).contains("\n    --root <folder> "),
        "{}",
        text(&help.stdout)
    );

    let out = cmd()
        .args(["run", "--root"])
        .arg(&folder)
        .arg("--wasm")
        .arg(&fs_roundtrip)
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(0), "{}", text(&out.stderr));
    assert_eq!(text(&out.stdout), "data-from-root");
    assert!(folder.join("ro.txt").is_file());
}

/// A run of a program whose file in the store changed says so in the library's words and exits
/// 3, as a program not downloaded does: the store holds no copy it can run.
#[test]
fn a_run_of_a_changed_program_says_it_does_not_match_its_pins_and_exits_3() {
    let demo = Demo::new();
    let server = Server::start(demo.routes(), Duration::ZERO);
    let got = demo
        .cmd("download", &["demo"])
        .env("WASIVERSE_BASE_URL", &server.url)
        .output()
        .unwrap();
    assert_eq!(got.status.code(), Some(0), "{}", text(&got.stderr));
    let file = demo
        .store()
        .join("v9.9.9-test")
        .join("demo")
        .join("demo.wasm");
    let mut bytes = std::fs::read(&file).unwrap();
    bytes[0] ^= 1;
    std::fs::write(&file, bytes).unwrap();
    let out = demo
        .cmd("run", &["--no-download", "demo"])
        .output()
        .unwrap();
    let err = text(&out.stderr);
    assert_eq!(out.status.code(), Some(3), "{err}");
    assert!(
        err.starts_with("error: demo is in the store but does not match its pins ("),
        "{err}"
    );
}

/// `--max-memory-bytes` bounds a run's memory in bytes, as every library's `max_memory_bytes`
/// does, and `--json` reports the most the program held. A module that starts with two pages
/// of memory, 128 KiB, cannot start under one page and runs under two.
#[test]
fn the_memory_limit_is_named_in_bytes_and_the_run_reports_its_peak() {
    let tmp = TempDir::new().unwrap();
    let two_pages = tmp.path().join("two_pages.wasm");
    let src = r#"(module
      (memory (export "memory") 2)
      (func (export "_start")))"#;
    std::fs::write(&two_pages, wat::parse_str(src).unwrap()).unwrap();
    let run = |limit: &str| {
        cmd()
            .args(["run", "--json", "--max-memory-bytes", limit, "--wasm"])
            .arg(&two_pages)
            .output()
            .unwrap()
    };
    let fits = run("131072");
    assert_eq!(fits.status.code(), Some(0), "{}", text(&fits.stderr));
    let report: serde_json::Value = serde_json::from_slice(&fits.stdout).unwrap();
    assert_eq!(report["peak_memory_bytes"], 131072, "{report}");
    let short = run("65536");
    assert_ne!(short.status.code(), Some(0), "{}", text(&short.stdout));
    for refused in ["0", "4294967297"] {
        let out = run(refused);
        assert_eq!(out.status.code(), Some(2), "{}", text(&out.stderr));
        assert!(
            text(&out.stderr).contains("--max-memory-bytes"),
            "{}",
            text(&out.stderr)
        );
    }
    let old = cmd()
        .args(["run", "--max-memory-mib", "1", "--wasm"])
        .arg(&two_pages)
        .output()
        .unwrap();
    assert_eq!(old.status.code(), Some(2), "{}", text(&old.stderr));
}

/// A time limit too long to hold is a usage error, not a crash.
#[test]
fn a_time_limit_too_long_to_hold_is_refused_as_a_usage_error() {
    let tmp = TempDir::new().unwrap();
    let wasm = tmp.path().join("exit0.wasm");
    std::fs::write(&wasm, guest_wasm(0)).unwrap();
    for secs in ["1e300", "1e20"] {
        let out = cmd()
            .args(["run", "--timeout-s", secs, "--wasm"])
            .arg(&wasm)
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(2), "{}", text(&out.stderr));
        assert!(
            text(&out.stderr).contains("--timeout-s"),
            "{}",
            text(&out.stderr)
        );
    }
}

#[test]
fn a_time_limit_too_short_to_hold_is_refused_as_a_usage_error() {
    let tmp = TempDir::new().unwrap();
    let wasm = tmp.path().join("exit0.wasm");
    std::fs::write(&wasm, guest_wasm(0)).unwrap();
    for secs in ["1e-300", "4.9e-324", "1e-10"] {
        let out = cmd()
            .args(["run", "--timeout-s", secs, "--wasm"])
            .arg(&wasm)
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(2), "{}", text(&out.stderr));
        assert!(
            text(&out.stderr).contains("--timeout-s"),
            "{}",
            text(&out.stderr)
        );
    }
}

/// A file over a compile limit is refused before the command reads its standard input, so a run
/// whose input never ends is refused at once and does not wait for it.
#[test]
fn run_wasm_refuses_a_file_over_a_compile_limit_before_it_reads_the_input() {
    let tmp = TempDir::new().unwrap();
    let wasm = tmp.path().join("branches.wasm");
    std::fs::write(&wasm, many_branches()).unwrap();
    for limits in [&[][..], &["--max-wasm-bytes", "100"][..]] {
        let mut child = cmd()
            .args(["run", "--wasm", wasm.to_str().unwrap()])
            .args(limits)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        // The input stays open and holds nothing, as a terminal's would.
        let input = child.stdin.take();
        let mut waited = Duration::ZERO;
        while child.try_wait().unwrap().is_none() && waited < Duration::from_secs(20) {
            thread::sleep(Duration::from_millis(50));
            waited += Duration::from_millis(50);
        }
        let ended = child.try_wait().unwrap().is_some();
        if !ended {
            child.kill().unwrap();
        }
        drop(input);
        let got = child.wait_with_output().unwrap();
        assert!(ended, "the command waited for its input: {limits:?}");
        assert_eq!(got.status.code(), Some(1), "{}", text(&got.stderr));
        assert!(
            text(&got.stderr).contains("over --max-wasm-"),
            "{}",
            text(&got.stderr)
        );
    }
}

/// A run of 30,000 branches in one function: an estimated compile cost over the default. They
/// follow a return, so the compiler skips them, and a compile with the limit lifted is quick.
fn many_branches() -> Vec<u8> {
    let branches = "(br_if 0 (i32.const 0))".repeat(30_000);
    wat::parse_str(format!(
        r#"(module (memory (export "memory") 1) (func (export "_start") return {branches}))"#
    ))
    .unwrap()
}

#[test]
fn each_command_that_compiles_a_file_of_your_own_holds_it_to_the_compile_limits() {
    let tmp = TempDir::new().unwrap();
    let wasm = tmp.path().join("blocks.wasm");
    std::fs::write(&wasm, many_branches()).unwrap();
    let out = tmp.path().join("blocks.cwasm");
    let compile = |limits: &[&str]| {
        cmd()
            .args(["compile", "--wasm", wasm.to_str().unwrap()])
            .args(["--out", out.to_str().unwrap()])
            .args(limits)
            .output()
            .unwrap()
    };
    let run = |limits: &[&str]| {
        cmd()
            .args(["run", "--wasm", wasm.to_str().unwrap()])
            .args(limits)
            .output()
            .unwrap()
    };
    for got in [compile(&[]), run(&[])] {
        assert_eq!(got.status.code(), Some(1), "{}", text(&got.stderr));
        assert!(
            text(&got.stderr).contains("over --max-wasm-function-cost (1000)"),
            "{}",
            text(&got.stderr)
        );
    }
    let small = ["--max-wasm-bytes", "100"];
    for got in [compile(&small), run(&small)] {
        assert!(
            text(&got.stderr).contains("over --max-wasm-bytes (100)"),
            "{}",
            text(&got.stderr)
        );
    }
    let lifted = ["--max-wasm-function-cost", "none"];
    assert_eq!(compile(&lifted).status.code(), Some(0));
    assert!(out.is_file());
    assert_eq!(run(&lifted).status.code(), Some(0));
    for refused in [
        ["--max-wasm-function-cost", "0"],
        ["--max-wasm-branches", "10"],
        ["--max-wasm-blocks", "10"],
    ] {
        for got in [compile(&refused), run(&refused)] {
            assert_eq!(got.status.code(), Some(2), "{}", text(&got.stderr));
            assert!(
                text(&got.stderr).contains(refused[0]),
                "{}",
                text(&got.stderr)
            );
        }
    }
}

/// `wasiverse catalog` reports the download and unpacked sizes for this machine, never the sum of
/// every platform's or non-primary role's precompiled modules.
#[test]
fn catalog_sizes_count_this_platforms_files_alone() {
    let tmp = TempDir::new().unwrap();
    let manifest_path = tmp.path().join("artifacts.toml");
    let host = wasiverse_catalog::current_host_platform();
    let other = if host == "linux-x86_64" {
        "macos-aarch64"
    } else {
        "linux-x86_64"
    };
    let digest = "0".repeat(64);
    let mib = 1024 * 1024u64;
    let half = 512 * 1024u64;
    let toml = format!(
        r#"schema_version = 1
release_tag = "wasiverse-v0.1.0"
wasmtime_version = "51.0.2"
base_url = "https://example.invalid/releases"

[[programs]]
name = "demo"
tier = 1
version = "1.0.0"
license = "Apache-2.0"
exec_model = "reactor"
sessions = true
snapshots = true
tools = false
description = "demo"

[[programs.files]]
role = "snapshot"
asset_name = "demo-snapshot.wasm"
local_path = "demo/demo-snapshot.wasm"
sha256 = "{digest}"
size_bytes = {snap_sz}

[[programs.files]]
role = "plain"
asset_name = "demo.wasm.zst"
local_path = "demo/demo.wasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {plain_sz}
compressed_size_bytes = {half}

[[programs.files]]
role = "notices"
asset_name = "demo-notices.zip"
local_path = "demo/demo-notices.zip"
sha256 = "{digest}"
size_bytes = {half}

[[programs.files]]
role = "cwasm"
asset_name = "demo-snapshot-{host}-portable.cwasm.zst"
local_path = "demo/demo-snapshot-{host}-portable.cwasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {host_cwasm_unp}
compressed_size_bytes = {host_cwasm_dl}
platform = "{host}"
cpu_profile = "portable"
guest_role = "snapshot"

[[programs.files]]
role = "cwasm"
asset_name = "demo-{host}-portable.cwasm.zst"
local_path = "demo/demo-{host}-portable.cwasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {extra_unp}
compressed_size_bytes = {extra_dl}
platform = "{host}"
cpu_profile = "portable"
guest_role = "plain"

[[programs.files]]
role = "cwasm"
asset_name = "demo-snapshot-{other}-portable.cwasm.zst"
local_path = "demo/demo-snapshot-{other}-portable.cwasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {other_unp}
compressed_size_bytes = {other_dl}
platform = "{other}"
cpu_profile = "portable"
guest_role = "snapshot"

[[programs.files]]
role = "cwasm"
asset_name = "demo-snapshot-{host}-native.cwasm.zst"
local_path = "demo/demo-snapshot-{host}-native.cwasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {native_unp}
compressed_size_bytes = {native_dl}
platform = "{host}"
cpu_profile = "native"
guest_role = "snapshot"

[[programs]]
name = "otheronly"
tier = 2
version = "1.0.0"
license = "Apache-2.0"
exec_model = "command"
sessions = false
snapshots = false
tools = false
description = "otheronly"

[[programs.files]]
role = "plain"
asset_name = "otheronly.wasm.zst"
local_path = "otheronly/otheronly.wasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {plain_sz}
compressed_size_bytes = {half}

[[programs.files]]
role = "cwasm"
asset_name = "otheronly-{other}-portable.cwasm.zst"
local_path = "otheronly/otheronly-{other}-portable.cwasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {other_unp}
compressed_size_bytes = {other_dl}
platform = "{other}"
cpu_profile = "portable"
guest_role = "plain"

[[programs]]
name = "noprimary"
tier = 3
version = "1.0.0"
license = "Apache-2.0"
exec_model = "command"
sessions = false
snapshots = false
tools = false
description = "noprimary"

[[programs.files]]
role = "notices"
asset_name = "noprimary-notices.zip"
local_path = "noprimary/noprimary-notices.zip"
sha256 = "{digest}"
size_bytes = {half}

[[programs.files]]
role = "cwasm"
asset_name = "noprimary-{host}-portable.cwasm.zst"
local_path = "noprimary/noprimary-{host}-portable.cwasm"
sha256 = "{digest}"
compressed_sha256 = "{digest}"
size_bytes = {other_unp}
compressed_size_bytes = {other_dl}
platform = "{host}"
cpu_profile = "portable"
"#,
        snap_sz = 2 * mib,
        plain_sz = mib,
        host_cwasm_unp = 4 * mib,
        host_cwasm_dl = mib,
        extra_unp = 8 * mib,
        extra_dl = 2 * mib,
        other_unp = 16 * mib,
        other_dl = 4 * mib,
        native_unp = 32 * mib,
        native_dl = 8 * mib,
    );
    std::fs::write(&manifest_path, toml).unwrap();

    // Expected for `demo`: snapshot (2 MiB) + plain (0.5 MiB dl / 1 MiB unp) + notices (0.5 MiB)
    // + one matching snapshot portable cwasm for this host (1 MiB dl / 4 MiB unp) = 4.0 MiB / 7.5 MiB.
    let want_demo_dl = 2 * mib + half + half + mib;
    let want_demo_unp = 2 * mib + mib + half + 4 * mib;
    // Expected for `otheronly`: only its non-cwasm file (0.5 MiB dl / 1.0 MiB unp).
    let want_other_dl = half;
    let want_other_unp = mib;
    // Expected for `noprimary`: only notices (0.5 MiB / 0.5 MiB); without a primary program file,
    // a download never fetches the precompiled module.
    let want_noprimary_dl = half;
    let want_noprimary_unp = half;

    let want_demo_row = format!(
        "{:<10} {:<4} {:<10} {:<10} {:<10} {:<24} {}",
        "demo", 1, "reactor", "4.0 MiB", "7.5 MiB", "-", "cwasm,notices,plain,snapshot"
    );
    let want_other_row = format!(
        "{:<10} {:<4} {:<10} {:<10} {:<10} {:<24} {}",
        "otheronly", 2, "command", "512.0 KiB", "1.0 MiB", "-", "plain"
    );
    let want_noprimary_row = format!(
        "{:<10} {:<4} {:<10} {:<10} {:<10} {:<24} {}",
        "noprimary", 3, "command", "512.0 KiB", "512.0 KiB", "-", "notices"
    );

    let table = cmd()
        .args(["catalog", "--catalog", manifest_path.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(table.status.code(), Some(0), "{}", text(&table.stderr));
    let out = text(&table.stdout);
    let lines: Vec<&str> = out.lines().collect();
    assert_eq!(lines.get(1), Some(&want_demo_row.as_str()), "{lines:?}");
    assert_eq!(lines.get(2), Some(&want_other_row.as_str()), "{lines:?}");
    assert_eq!(
        lines.get(3),
        Some(&want_noprimary_row.as_str()),
        "{lines:?}"
    );

    // Bare `wasiverse download` prints the same host-scoped table on stderr.
    let bare = cmd()
        .args(["download", "--catalog", manifest_path.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(bare.status.code(), Some(2));
    let bare_err = text(&bare.stderr);
    assert!(bare_err.contains(&want_demo_row), "{bare_err}");
    assert!(bare_err.contains(&want_other_row), "{bare_err}");
    assert!(bare_err.contains(&want_noprimary_row), "{bare_err}");

    let json_out = cmd()
        .args([
            "catalog",
            "--json",
            "--catalog",
            manifest_path.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(
        json_out.status.code(),
        Some(0),
        "{}",
        text(&json_out.stderr)
    );
    let doc: serde_json::Value = serde_json::from_slice(&json_out.stdout).unwrap();
    let programs = doc["programs"].as_array().unwrap();
    let demo_json = programs.iter().find(|p| p["name"] == "demo").unwrap();
    assert_eq!(demo_json["download_bytes"].as_u64(), Some(want_demo_dl));
    assert_eq!(demo_json["unpacked_bytes"].as_u64(), Some(want_demo_unp));
    assert_eq!(
        demo_json["roles"],
        serde_json::json!(["cwasm", "notices", "plain", "snapshot"])
    );
    let other_json = programs.iter().find(|p| p["name"] == "otheronly").unwrap();
    assert_eq!(other_json["download_bytes"].as_u64(), Some(want_other_dl));
    assert_eq!(other_json["unpacked_bytes"].as_u64(), Some(want_other_unp));
    assert_eq!(other_json["roles"], serde_json::json!(["plain"]));
    let noprimary_json = programs.iter().find(|p| p["name"] == "noprimary").unwrap();
    assert_eq!(
        noprimary_json["download_bytes"].as_u64(),
        Some(want_noprimary_dl)
    );
    assert_eq!(
        noprimary_json["unpacked_bytes"].as_u64(),
        Some(want_noprimary_unp)
    );
    assert_eq!(noprimary_json["roles"], serde_json::json!(["notices"]));
}
