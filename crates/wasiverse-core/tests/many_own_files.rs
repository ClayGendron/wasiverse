//! A service that runs its users' own WebAssembly files meets new ones all day, and most of them
//! are small. This binary lowers a limit of the whole process, so it holds only this test.
#![cfg(target_os = "linux")]

use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, RunConfig};

const MOST_OPEN: u64 = 128;

fn open_files() -> usize {
    std::fs::read_dir("/proc/self/fd").unwrap().count()
}

#[test]
fn many_small_files_of_ones_own_leave_half_of_the_open_files_free() {
    let limit = libc::rlimit {
        rlim_cur: MOST_OPEN,
        rlim_max: MOST_OPEN,
    };
    // SAFETY: the call reads `limit` alone.
    assert_eq!(unsafe { libc::setrlimit(libc::RLIMIT_NOFILE, &limit) }, 0);
    let engine = SandboxEngine::new(PoolConfig::on_demand(), CacheConfig::default()).unwrap();
    let before = open_files();
    for n in 0..300 {
        let wasm = wat::parse_str(format!(
            r#"(module (memory (export "memory") 1) (data (i32.const 16) "file {n}")
                (func (export "_start")))"#
        ))
        .unwrap();
        engine
            .run_wasm(&wasm, RunConfig::default(), |_, _| unreachable!())
            .unwrap_or_else(|e| panic!("file {n}: {e}"));
    }
    let held = open_files() - before;
    assert!(
        held > 0,
        "a module holds an open file, or this test shows nothing"
    );
    // The modules may hold half, and the runs' own memory a few more.
    assert!(
        held <= MOST_OPEN as usize / 2 + 4,
        "{held} files are held open"
    );
}
