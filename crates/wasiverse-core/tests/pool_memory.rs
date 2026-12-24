//! What a pool keeps of the memory its runs used. This binary reads the memory of the whole
//! process, so it holds only this test.
#![cfg(all(target_os = "linux", feature = "pooling"))]

use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, RunConfig};

fn resident_mib() -> usize {
    let pages = std::fs::read_to_string("/proc/self/statm").unwrap();
    pages.split(' ').nth(1).unwrap().parse::<usize>().unwrap() >> 8
}

/// Each file fills 5 MiB, and a pool has a memory ready for each of the last files it met. It
/// gives most of what they used back to the system.
#[test]
fn a_pool_that_met_many_files_keeps_little_of_their_memory() {
    let cache = CacheConfig {
        dir: None,
        ..CacheConfig::default()
    };
    let engine = SandboxEngine::new(PoolConfig::default(), cache).unwrap();
    let before = resident_mib();
    for n in 0..300 {
        let wasm = wat::parse_str(format!(
            r#"(module (memory (export "memory") 80) (data (i32.const 16) "file {n}")
                (func (export "_start")
                    (memory.fill (i32.const 0) (i32.const 1) (i32.const 5242880))))"#
        ))
        .unwrap();
        engine
            .run_wasm(&wasm, RunConfig::default(), |_, _| unreachable!())
            .unwrap();
    }
    let kept = resident_mib() - before;
    assert!(kept < 192, "{kept} MiB are kept");
}
