//! A service that runs its users' own WebAssembly files meets new ones all day, and most of them
//! are small. This binary lowers a limit of the whole process, so its tests take turns.
#![cfg(target_os = "linux")]

use std::sync::{Mutex, MutexGuard, PoisonError};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::{CacheConfig, DEFAULT_ARBITRARY_LRU_BYTES};
use wasiverse_core::config::{PoolConfig, RunConfig};

const MOST_OPEN: u64 = 128;

/// Take this process's turn, with the limit in place.
fn alone() -> MutexGuard<'static, ()> {
    static ALONE: Mutex<()> = Mutex::new(());
    let alone = ALONE.lock().unwrap_or_else(PoisonError::into_inner);
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: the first call writes `limit` alone, and the second reads it.
    unsafe {
        assert_eq!(libc::getrlimit(libc::RLIMIT_NOFILE, &raw mut limit), 0);
        limit.rlim_cur = MOST_OPEN;
        assert_eq!(libc::setrlimit(libc::RLIMIT_NOFILE, &limit), 0);
    }
    alone
}

fn engine(canonicalize_nans: bool) -> SandboxEngine {
    let pool = PoolConfig {
        canonicalize_nans,
        ..PoolConfig::on_demand()
    };
    SandboxEngine::new(pool, CacheConfig::default()).unwrap()
}

fn open_files() -> usize {
    std::fs::read_dir("/proc/self/fd").unwrap().count()
}

/// The `n`th of the small files.
fn small_file(n: usize) -> Vec<u8> {
    wat::parse_str(format!(
        r#"(module (memory (export "memory") 1) (data (i32.const 16) "file {n}")
            (func (export "_start")))"#
    ))
    .unwrap()
}

#[test]
fn many_small_files_of_ones_own_leave_half_of_the_open_files_free() {
    let _alone = alone();
    let engine = engine(false);
    let before = open_files();
    for n in 0..300 {
        engine
            .run_wasm(&small_file(n), RunConfig::default(), |_, _| unreachable!())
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

/// The engines of one process share what its modules may hold. A run that asks for one form of
/// every NaN has an engine of its own.
#[test]
fn two_engines_leave_open_files_for_the_program_around_them() {
    let _alone = alone();
    let engines = [engine(false), engine(true)];
    let before = open_files();
    for n in 0..200 {
        for engine in &engines {
            engine
                .run_wasm(&small_file(n), RunConfig::default(), |_, _| unreachable!())
                .unwrap_or_else(|e| panic!("file {n}: {e}"));
        }
    }
    // The first to fill its share took it before there was a second.
    let held = open_files() - before;
    assert!(
        held <= MOST_OPEN as usize / 2 + 8,
        "{held} files are held open"
    );
}

/// A file longer than all the bytes that are kept is compiled at each run, and nothing of it stays.
#[test]
fn a_file_too_large_to_keep_leaves_nothing_behind() {
    let _alone = alone();
    let engine = engine(false);
    let mut wasm = small_file(0);
    // A section of the file's own makes it long, and costs nothing to compile.
    let length = DEFAULT_ARBITRARY_LRU_BYTES as u32;
    wasm.push(0);
    wasm.extend((0..5).map(|n| (length >> (7 * n)) as u8 & 0x7f | if n < 4 { 0x80 } else { 0 }));
    let end = wasm.len() + length as usize;
    wasm.extend(b"\x04long");
    wasm.resize(end, 1);
    let run = || {
        let pre = engine.prepare_arbitrary_wasm(&wasm, false, None).unwrap();
        engine
            .run_sync(pre, RunConfig::default(), |_, _| unreachable!())
            .unwrap();
    };
    run();
    let before = open_files();
    for _ in 0..3 {
        run();
    }
    assert_eq!(open_files(), before);
}
