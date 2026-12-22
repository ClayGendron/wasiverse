//! Setup the test files share. Each file uses a part of it.
#![allow(dead_code)]

use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::thread;
use std::time::Duration;

use wasiverse::{Cache, Catalog, Wasiverse, WasiverseOptions};
use wasiverse_catalog::sha256_hex;

pub fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..")
}

/// A module of the conformance suite's, by its file name.
pub fn fixture(name: &str) -> Vec<u8> {
    wat::parse_file(repo_root().join("conformance/fixtures").join(name)).unwrap()
}

/// A module of the Node library's tests, by its file name.
pub fn node_fixture(name: &str) -> Vec<u8> {
    let folder = repo_root().join("crates/wasiverse-node/test/fixtures");
    wat::parse_file(folder.join(name)).unwrap()
}

/// A command that does nothing and exits 0.
pub fn empty_wasm() -> Vec<u8> {
    wat::parse_str(r#"(module (memory (export "memory") 1) (func (export "_start")))"#).unwrap()
}

/// A command that exits `code`.
pub fn exit_wasm(code: u32) -> Vec<u8> {
    wat::parse_str(format!(
        r#"(module
             (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
             (memory (export "memory") 1)
             (func (export "_start") (call $exit (i32.const {code}))))"#
    ))
    .unwrap()
}

/// A command that writes `text` to standard output and exits `code`.
pub fn print_wasm(text: &str, code: u32) -> Vec<u8> {
    wat::parse_str(format!(
        r#"(module
          (import "wasi_snapshot_preview1" "fd_write"
            (func $fd_write (param i32 i32 i32 i32) (result i32)))
          (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
          (memory (export "memory") 1)
          (data (i32.const 16) "{data}")
          (func (export "_start")
            (i32.store (i32.const 0) (i32.const 16))
            (i32.store (i32.const 4) (i32.const {len}))
            (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))
            (call $proc_exit (i32.const {code}))))"#,
        data = text.replace('\n', "\\n"),
        len = text.len(),
    ))
    .unwrap()
}

/// Options over `store` with the built-in catalog and no compile cache.
pub fn options(store: &Path) -> WasiverseOptions {
    let mut o = WasiverseOptions::default();
    o.store = Some(store.to_path_buf());
    o.cache = Cache::Off;
    o
}

/// A front door with the built-in catalog over an empty store of its own, with no compile cache.
/// The store's folder is gone once this returns, so it serves a caller's own modules alone.
pub fn front_door() -> Wasiverse {
    let store = tempfile::TempDir::new().unwrap();
    Wasiverse::with_options(options(store.path())).unwrap()
}

/// A front door over `store` whose catalog holds `programs`, each made by [`program_toml`].
pub fn catalog_door(store: &Path, programs: &[String]) -> Wasiverse {
    let mut o = options(store);
    o.catalog = Some(catalog(programs));
    Wasiverse::with_options(o).unwrap()
}

/// A catalog of `programs`, under the release tag `v0.1.0`.
pub fn catalog(programs: &[String]) -> Catalog {
    let header = "schema_version = 1\nrelease_tag = \"v0.1.0\"\nwasmtime_version = \"51.0\"\n\
                  base_url = \"https://example.invalid\"\n";
    Catalog::from_toml_str(&format!("{header}{}", programs.concat())).unwrap()
}

/// The catalog's table for a program `name` of one file, `{name}.wasm`, in the role `role`.
/// `flags` are the lines that say what else it has, such as `sessions = true`.
pub fn program_toml(name: &str, flags: &str, role: &str, wasm: &[u8]) -> String {
    format!(
        r#"
[[programs]]
name = "{name}"
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
{flags}

[[programs.files]]
role = "{role}"
asset_name = "{name}.wasm"
local_path = "{name}/{name}.wasm"
size_bytes = {size}
sha256 = "{sha}"
"#,
        size = wasm.len(),
        sha = sha256_hex(wasm),
    )
}

/// Put the program `name`'s file where a store of the tag `v0.1.0` keeps it.
pub fn install(store: &Path, name: &str, wasm: &[u8]) {
    let dir = store.join("v0.1.0").join(name);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join(format!("{name}.wasm")), wasm).unwrap();
}

/// Make `dir`, its owner's alone, as a compile cache folder must be.
pub fn private_dir(dir: &Path) {
    std::fs::create_dir(dir).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
}

/// Every file under `dir`, at any depth; none where there is no such folder.
pub fn walk_files(dir: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    for e in std::fs::read_dir(dir).into_iter().flatten().flatten() {
        let p = e.path();
        if p.is_dir() {
            found.extend(walk_files(&p));
        } else {
            found.push(p);
        }
    }
    found
}

/// Whether a download left a file of its own making under `dir`.
pub fn has_temp_files(dir: &Path) -> bool {
    walk_files(dir)
        .iter()
        .any(|p| p.file_name().unwrap().to_string_lossy().contains(".tmp."))
}

/// A loopback HTTP server that counts requests and may wait before each answer.
pub struct Server {
    pub url: String,
    addr: SocketAddr,
    hits: Arc<AtomicUsize>,
    stop: Arc<AtomicBool>,
    join: Option<thread::JoinHandle<()>>,
}

impl Server {
    pub fn start(routes: BTreeMap<String, Vec<u8>>, delay: Duration) -> Self {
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

    pub fn hits(&self) -> usize {
        self.hits.load(Ordering::Acquire)
    }

    pub fn reset_hits(&self) {
        self.hits.store(0, Ordering::Release);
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
pub fn dead_url() -> String {
    let l = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = l.local_addr().unwrap();
    drop(l);
    format!("http://{addr}")
}
