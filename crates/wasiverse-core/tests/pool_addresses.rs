//! A system may give a process fewer addresses than a pool asks for at first. This binary lowers
//! a limit of the whole process, so it holds only this test.
#![cfg(all(target_os = "linux", target_pointer_width = "64", feature = "pooling"))]

use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, RunConfig};

#[test]
fn a_pool_is_made_where_a_process_has_512_gib_of_addresses() {
    let limit = libc::rlimit {
        rlim_cur: 512 << 30,
        rlim_max: 512 << 30,
    };
    // SAFETY: the call reads `limit` alone.
    assert_eq!(unsafe { libc::setrlimit(libc::RLIMIT_AS, &limit) }, 0);
    let pool = PoolConfig {
        total_core_instances: 16,
        max_memory_size: 1 << 30,
        ..PoolConfig::default()
    };
    let engine = SandboxEngine::new(pool, CacheConfig::default()).unwrap();
    let wasm = wat::parse_str(r#"(module (memory (export "memory") 1) (func (export "_start")))"#);
    let out = engine
        .run_wasm(&wasm.unwrap(), RunConfig::default(), |_, _| unreachable!())
        .unwrap();
    assert_eq!(
        out.termination,
        wasiverse_core::error::Termination::Exited(0)
    );
}
