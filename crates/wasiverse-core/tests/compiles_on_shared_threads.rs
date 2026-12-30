//! Wasmtime compiles on the threads of rayon, and a caller may ask for its programs from a
//! parallel loop of its own, which runs on the same threads.
#![cfg(feature = "cranelift")]

use std::sync::mpsc;
use std::time::Duration;
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{PoolConfig, RunConfig};

/// A file that takes a while to compile, in parts, on every thread there is.
fn slow_to_compile() -> Vec<u8> {
    let body = "(local.set 0 (i32.mul (i32.add (local.get 0) (i32.const 7)) (local.get 0)))";
    let function = format!("(func (param i32) {})", body.repeat(200));
    wat::parse_str(format!(
        "(module (memory (export \"memory\") 1) (func (export \"_start\")) {})",
        function.repeat(60)
    ))
    .unwrap()
}

/// One thread compiles a file, and every thread that compiles share then wants the same one. Were
/// they to wait for it, none would be left to compile its parts, and all would wait for ever.
#[test]
fn a_parallel_loop_wants_what_another_thread_compiles() {
    let (ended, wait) = mpsc::channel();
    std::thread::spawn(move || {
        let cache = CacheConfig {
            dir: None,
            ..CacheConfig::default()
        };
        let engine = SandboxEngine::new(PoolConfig::on_demand(), cache).unwrap();
        let wasm = slow_to_compile();
        let run = || {
            engine
                .run_wasm(&wasm, RunConfig::default(), |_, _| unreachable!())
                .unwrap()
        };
        let compile = || engine.load_or_compile_wasm(&wasm, None).unwrap();
        std::thread::scope(|scope| {
            scope.spawn(run);
            std::thread::sleep(Duration::from_millis(5));
            rayon_core::broadcast(|_| run());
        });
        std::thread::scope(|scope| {
            scope.spawn(compile);
            std::thread::sleep(Duration::from_millis(5));
            rayon_core::broadcast(|_| compile());
        });
        ended.send(()).unwrap();
    });
    wait.recv_timeout(Duration::from_secs(120))
        .expect("the compile ends");
}
