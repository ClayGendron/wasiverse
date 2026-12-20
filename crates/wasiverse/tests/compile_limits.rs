#![forbid(unsafe_code)]
//! A WebAssembly file of the caller's own is compiled before it runs, and nothing stops the
//! compile. So a file over a compile limit is refused before it is compiled, and the time a
//! compile took counts against the call's time limit.

use std::time::{Duration, Instant};
use wasiverse::{Cache, Error, RunOptions, StopReason, Wasiverse, WasiverseOptions};

fn front_door() -> Wasiverse {
    let store = tempfile::TempDir::new().unwrap();
    Wasiverse::with_options(WasiverseOptions {
        store: Some(store.path().to_path_buf()),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap()
}

fn leb(mut n: u64, out: &mut Vec<u8>) {
    loop {
        let byte = (n & 0x7f) as u8;
        n >>= 7;
        if n == 0 {
            out.push(byte);
            return;
        }
        out.push(byte | 0x80);
    }
}

fn section(id: u8, body: &[u8], out: &mut Vec<u8>) {
    out.push(id);
    leb(body.len() as u64, out);
    out.extend_from_slice(body);
}

/// One `_start` with `locals` i64 locals, `loops` empty loops, then a read of each local. The
/// compiler's work on it grows with its loops times its locals, and with its loops squared.
fn loops_and_locals(locals: u64, loops: u64) -> Vec<u8> {
    let mut body = vec![1];
    leb(locals, &mut body);
    body.push(0x7e);
    for _ in 0..loops {
        body.extend_from_slice(b"\x03\x40\x41\x00\x0d\x00\x0b");
    }
    for i in 0..locals {
        body.push(0x20);
        leb(i, &mut body);
        body.push(0x1a);
    }
    body.push(0x0b);
    let mut code = vec![1];
    leb(body.len() as u64, &mut code);
    code.extend_from_slice(&body);
    let mut m = b"\0asm\x01\0\0\0".to_vec();
    section(1, b"\x01\x60\x00\x00", &mut m);
    section(3, b"\x01\x00", &mut m);
    section(5, b"\x01\x00\x01", &mut m);
    section(7, b"\x02\x06_start\x00\x00\x06memory\x02\x00", &mut m);
    section(10, &code, &mut m);
    m
}

fn refusal(wv: &Wasiverse, wasm: &[u8], opts: RunOptions) -> String {
    match wv.run_wasm(wasm, &["m"], opts) {
        Err(Error::Invalid { message }) => message,
        other => panic!("not refused as invalid: {other:?}"),
    }
}

#[test]
fn a_file_over_a_compile_limit_is_refused_before_it_is_compiled() {
    let wv = front_door();
    let began = Instant::now();
    assert_eq!(
        refusal(&wv, &loops_and_locals(0, 10_001), RunOptions::default()),
        "function 0 of the WebAssembly file holds 10001 blocks, over max_wasm_blocks (10000)"
    );
    assert_eq!(
        refusal(&wv, &loops_and_locals(1_001, 1_000), RunOptions::default()),
        "function 0 of the WebAssembly file holds 1000 blocks and 1001 locals, 1001000 block \
         locals, over max_wasm_block_locals (1000000)"
    );
    assert!(
        began.elapsed() < Duration::from_secs(5),
        "a refusal came after a compile"
    );
}

#[test]
fn each_compile_limit_is_an_option_that_none_lifts() {
    let wv = front_door();
    let small = loops_and_locals(10, 10);
    let with = |bytes: Option<usize>, blocks: Option<u64>, block_locals: Option<u64>| RunOptions {
        max_wasm_bytes: bytes,
        max_wasm_blocks: blocks,
        max_wasm_block_locals: block_locals,
        ..RunOptions::default()
    };
    assert_eq!(
        refusal(&wv, &small, with(Some(100), None, None)),
        format!(
            "the WebAssembly file is {} bytes, over max_wasm_bytes (100)",
            small.len()
        )
    );
    assert!(refusal(&wv, &small, with(None, Some(9), None)).contains("max_wasm_blocks (9)"));
    assert!(
        refusal(&wv, &small, with(None, None, Some(99))).contains("max_wasm_block_locals (99)")
    );
    for limit in [with(Some(0), None, None), with(None, Some(0), None)] {
        assert!(refusal(&wv, &small, limit).contains("must be positive"));
    }
    let lifted = wv.run_wasm(&small, &["m"], with(Some(small.len()), None, None));
    assert_eq!(lifted.unwrap().exit_code, Some(0));
}

#[test]
fn the_time_a_compile_takes_counts_against_the_time_limit() {
    let wv = front_door();
    let slow = loops_and_locals(50, 500);
    let short = RunOptions {
        timeout: Some(Duration::from_millis(1)),
        ..RunOptions::default()
    };
    let began = Instant::now();
    let done = wv.run_wasm(&slow, &["m"], short).unwrap();
    assert!(
        began.elapsed() > Duration::from_millis(1),
        "the compile must take longer than the limit for this check to mean anything"
    );
    // The compile used the whole limit, so none of the program ran: it ends as a timeout.
    assert_eq!(
        (
            done.stopped.as_ref().map(StopReason::as_str),
            done.exit_code,
            done.fuel_used
        ),
        (Some("timeout"), None, Some(0))
    );
    // A compiled file is kept, so a second call has the whole limit for the program.
    let again = wv
        .run_wasm(
            &slow,
            &["m"],
            RunOptions {
                timeout: Some(Duration::from_secs(30)),
                ..RunOptions::default()
            },
        )
        .unwrap();
    assert_eq!((again.stopped, again.exit_code), (None, Some(0)));
}

#[test]
fn a_file_compiled_once_runs_from_the_cache_under_stricter_limits() {
    let wv = front_door();
    let module = loops_and_locals(10, 11);
    let strict = || RunOptions {
        max_wasm_block_locals: Some(99),
        ..RunOptions::default()
    };
    // On a cold cache the file is over the limit and is refused uncompiled.
    assert!(refusal(&wv, &module, strict()).contains("over max_wasm_block_locals (99)"));
    let loose = RunOptions {
        max_wasm_block_locals: None,
        ..RunOptions::default()
    };
    assert_eq!(
        wv.run_wasm(&module, &["m"], loose).unwrap().exit_code,
        Some(0)
    );
    // The limits bound compiling, not running. These bytes are compiled now, so they run from
    // the cache under the stricter limit.
    assert_eq!(
        wv.run_wasm(&module, &["m"], strict()).unwrap().exit_code,
        Some(0)
    );
    // The size is checked on every call, a cached file's too.
    let small = RunOptions {
        max_wasm_bytes: Some(10),
        ..RunOptions::default()
    };
    assert!(refusal(&wv, &module, small).contains("over max_wasm_bytes (10)"));
    // Another front door keeps a cache of its own, so there the file is refused again.
    assert!(refusal(&front_door(), &module, strict()).contains("max_wasm_block_locals (99)"));
}
