#![forbid(unsafe_code)]
//! What a Rust program that embeds wasiverse can count on, built as such a program is told to
//! build it: on `wasiverse` alone, with `default-features = false` (no command, no download, no
//! Tokio), beside a Wasmtime engine of the program's own of the same version. A run suspended at
//! a host call holds nothing the program's own engine needs, dropping a suspended run ends it at
//! once and the next run starts, and a run with every source of change fixed repeats exactly.

use wasiverse::{
    Answer, Cache, Determinism, Event, Next, OnHostCall, RunOptions, Wasiverse, WasiverseOptions,
};
use wasmtime::{Config, Engine, Instance, Module, Store};

const HELPER_MODULE_WAT: &str = r#"
(module
  (func (export "add") (param i32 i32) (result i32)
    (i32.add (local.get 0) (local.get 1)))
)
"#;

const DETERMINISTIC_GUEST_WAT: &str = r#"
(module
  (import "wasi_snapshot_preview1" "random_get" (func $rand (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "clock_time_get" (func $clock (param i32 i64 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $write (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (func (export "_start")
    (drop (call $rand (i32.const 104) (i32.const 16)))
    (drop (call $clock (i32.const 0) (i64.const 1) (i32.const 120)))
    (i32.store (i32.const 0) (i32.const 104))
    (i32.store (i32.const 4) (i32.const 24))
    (drop (call $write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))
  )
)
"#;

const SUSPENDING_GUEST_WAT: &str = r#"
(module
  (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (func (export "host_alloc") (param i32) (result i32) (i32.const 2048))
  (func (export "_start")
    (drop (call $door (i32.const 0) (i32.const 4) (i32.const 64) (i32.const 68)))
    (drop (call $door (i32.const 0) (i32.const 4) (i32.const 64) (i32.const 68)))
  )
)
"#;

fn run_embedder_check() {
    let store = tempfile::TempDir::new().expect("store folder");
    let wv = Wasiverse::with_options(WasiverseOptions {
        store: Some(store.path().to_path_buf()),
        cache: Cache::Off,
        pooling: true,
        ..WasiverseOptions::default()
    })
    .expect("wasiverse");

    // 1. The program's own engine, of the Wasmtime version wasiverse is built with.
    let mut own_cfg = Config::new();
    own_cfg.epoch_interruption(true);
    // Every engine in a process must catch traps the same way, and wasiverse's use signals.
    own_cfg.macos_use_mach_ports(false);
    let own_engine = Engine::new(&own_cfg).expect("the program's own engine");

    // 2. A run suspended at a host call, while the program's own engine runs a module.
    let suspending = wat::parse_str(SUSPENDING_GUEST_WAT).unwrap();
    // A run stepped by hand gives each host call to its caller. The callback would answer the
    // calls of a run that is not.
    let opts = RunOptions {
        on_host_call: Some(OnHostCall::new(|_| Some(b"ok".to_vec()))),
        ..RunOptions::default()
    };
    let mut run = wv
        .start_wasm(&suspending, &["suspend"], opts.clone())
        .expect("start");
    let first = run.step().expect("step");
    let Next::Event(Event::HostCall { .. }) = first else {
        panic!("the run did not stop at its host call: {first:?}");
    };
    let helper = Module::new(&own_engine, wat::parse_str(HELPER_MODULE_WAT).unwrap()).unwrap();
    let mut helper_store = Store::new(&own_engine, ());
    helper_store.set_epoch_deadline(10);
    let helper_inst = Instance::new(&mut helper_store, &helper, &[]).unwrap();
    let add = helper_inst
        .get_typed_func::<(i32, i32), i32>(&mut helper_store, "add")
        .unwrap();
    assert_eq!(add.call(&mut helper_store, (19, 23)).unwrap(), 42);

    // 3. Dropping the suspended run ends it; the next run starts and is answered to its end.
    drop(run);
    let mut again = wv
        .start_wasm(&suspending, &["suspend"], opts)
        .expect("start again");
    let mut calls = 0;
    let done = loop {
        match again.step().expect("step") {
            Next::Event(Event::HostCall { .. }) => {
                calls += 1;
                again
                    .answer(Answer::HostCall(Some(b"ok".to_vec())))
                    .unwrap();
            }
            Next::Event(other) => panic!("an event the run cannot send: {other:?}"),
            Next::Done(done) => break done,
        }
    };
    assert_eq!(calls, 2);
    assert_eq!(done.exit_code, Some(0), "{done:?}");

    // 4. Two runs with the same seed and virtual clocks repeat byte for byte and fuel for fuel.
    let det_wasm = wat::parse_str(DETERMINISTIC_GUEST_WAT).unwrap();
    let run_once = || {
        wv.run_wasm(
            &det_wasm,
            &["replay"],
            RunOptions {
                determinism: Determinism::deterministic([0x42; 32]),
                ..RunOptions::default()
            },
        )
        .expect("replay run")
    };
    let r1 = run_once();
    let r2 = run_once();
    assert_eq!(r1.exit_code, Some(0), "{r1:?}");
    assert_eq!(r2.exit_code, Some(0), "{r2:?}");
    assert_eq!(r1.stdout.len(), 24);
    assert_eq!(r1.stdout, r2.stdout);
    assert_eq!(r1.fuel_used, r2.fuel_used);
    assert!(r1.fuel_used.unwrap() > 0);
}

fn main() {
    run_embedder_check();
    println!("embedder_check: ok");
}

#[cfg(test)]
mod tests {
    use super::run_embedder_check;

    #[test]
    fn an_embedder_on_wasiverse_alone_runs_beside_its_own_engine_and_replays() {
        run_embedder_check();
    }
}
