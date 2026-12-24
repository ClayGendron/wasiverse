//! A service that runs its users' own WebAssembly files meets new ones all day, and most of them
//! are small. This binary lowers a limit of the whole process, so its tests take turns.
#![cfg(target_os = "linux")]

use std::sync::{Mutex, MutexGuard, PoisonError};
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::{CacheConfig, DEFAULT_ARBITRARY_LRU_BYTES};
use wasiverse_core::config::{PoolConfig, RunConfig};
use wasiverse_core::error::Termination;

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
    let held = open_files() - before;
    assert!(
        held <= MOST_OPEN as usize / 2 + 4,
        "{held} files are held open"
    );
}

/// An engine that filled its share and went quiet gives up what a newer one's share takes.
#[test]
fn engines_filled_one_after_another_leave_half_of_the_open_files_free() {
    let _alone = alone();
    let before = open_files();
    let mut engines = Vec::new();
    for e in 0..5 {
        engines.push(engine(e % 2 == 1));
        for n in 0..100 {
            engines[e]
                .run_wasm(&small_file(n), RunConfig::default(), |_, _| unreachable!())
                .unwrap_or_else(|error| panic!("engine {e}, file {n}: {error}"));
            let held = open_files() - before;
            assert!(
                held <= MOST_OPEN as usize / 2 + 4,
                "{held} files are held open at engine {e}, file {n}"
            );
        }
    }
}

/// The `n`th of the files whose memory, table, and global take fuel to set up.
fn file_with_a_setup(n: usize) -> Vec<u8> {
    wat::parse_str(format!(
        r#"(module (memory (export "memory") 800) (table 10 funcref)
            (global i32 (i32.add (i32.const 1) (i32.const 2)))
            (elem (i32.const 0) func $f $f $f)
            (data (i32.const 16) "file {n}") (data (i32.const 40000000) "far")
            (func $f) (func (export "_start") (drop (i32.const 1))))"#
    ))
    .unwrap()
}

/// `wasm` with a section of its own, too long for the file to be kept. It costs nothing to compile.
fn too_long_to_keep(mut wasm: Vec<u8>) -> Vec<u8> {
    let length = DEFAULT_ARBITRARY_LRU_BYTES as u32;
    wasm.push(0);
    wasm.extend((0..5).map(|n| (length >> (7 * n)) as u8 & 0x7f | if n < 4 { 0x80 } else { 0 }));
    let end = wasm.len() + length as usize;
    wasm.extend(b"\x04long");
    wasm.resize(end, 1);
    wasm
}

/// The setup of a file with no `start` section is not the program's to pay for, kept or not.
#[test]
fn a_file_uses_the_same_fuel_whether_or_not_it_is_still_kept() {
    let _alone = alone();
    let old = engine(false);
    let file = file_with_a_setup(0);
    let run = |linked, max_fuel| {
        let config = RunConfig {
            max_fuel,
            ..RunConfig::default()
        };
        let out = old.run_sync(linked, config, |_, _| unreachable!()).unwrap();
        (out.termination, out.fuel_used)
    };
    let linked = |file: &[u8]| old.prepare_arbitrary_wasm(file, false, None).unwrap();
    let (ended, fuel) = run(linked(&file), None);
    assert_eq!(ended, Termination::Exited(0));
    let same = (ended, fuel);
    for max_fuel in [None, fuel] {
        let long = too_long_to_keep(file.clone());
        assert_eq!(
            run(linked(&long), max_fuel),
            same,
            "a file too long to keep"
        );

        let pushed_out = linked(&file);
        for n in 1..80 {
            linked(&file_with_a_setup(n));
        }
        assert_eq!(run(pushed_out, max_fuel), same, "let go of for others");

        let given_up = linked(&file);
        let new = engine(true);
        for n in 0..80 {
            new.prepare_arbitrary_wasm(&small_file(n), false, None)
                .unwrap();
            linked(&small_file(n));
        }
        assert_eq!(
            run(given_up, max_fuel),
            same,
            "let go of beside another engine"
        );
    }
}

/// A file longer than all the bytes that are kept is compiled at each run, and nothing of it stays.
#[test]
fn a_file_too_large_to_keep_leaves_nothing_behind() {
    let _alone = alone();
    let engine = engine(false);
    let wasm = too_long_to_keep(small_file(0));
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
