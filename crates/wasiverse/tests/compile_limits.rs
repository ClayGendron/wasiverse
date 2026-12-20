#![forbid(unsafe_code)]
//! A WebAssembly file of the caller's own is compiled before it runs, and nothing stops the
//! compile. So a file over a compile limit is refused before it is compiled, and the time a
//! compile took counts against the call's time limit.

use std::time::{Duration, Instant};
use wasiverse::{Cache, Error, RunOptions, StopReason, Wasiverse, WasiverseOptions};

fn front_door() -> Wasiverse {
    let store = tempfile::TempDir::new().unwrap();
    let mut opts = WasiverseOptions::default();
    opts.store = Some(store.path().to_path_buf());
    opts.cache = Cache::Off;
    Wasiverse::with_options(opts).unwrap()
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

/// One `_start` with `locals` i64 locals, `loops` loops that each hold a `br_if`, then a read of
/// each local. Each loop is two branches. The compiler's work on it grows with its branches
/// times its locals, and with its branches squared.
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

const I32: u8 = 0x7f;
const I64: u8 = 0x7e;

fn func_type(params: u64, results: u64) -> Vec<u8> {
    let mut t = vec![0x60];
    leb(params, &mut t);
    t.extend(std::iter::repeat_n(I32, params as usize));
    leb(results, &mut t);
    t.extend(std::iter::repeat_n(I32, results as usize));
    t
}

/// A module whose `_start` holds `locals` and `code`. Type 0 is `() -> ()`, and `types` follow it
/// as `(params, results)` of i32. Function 1 is an empty function of type 0, kept in a table of
/// one when `table` is set. With `tag`, the module holds one tag of that type.
fn module(
    types: &[(u64, u64)],
    tag: Option<u64>,
    table: bool,
    locals: &[(u64, u8)],
    code: &[u8],
) -> Vec<u8> {
    let mut m = b"\0asm\x01\0\0\0".to_vec();
    let mut ts = Vec::new();
    leb(1 + types.len() as u64, &mut ts);
    ts.extend(func_type(0, 0));
    for (p, r) in types {
        ts.extend(func_type(*p, *r));
    }
    section(1, &ts, &mut m);
    section(3, b"\x02\x00\x00", &mut m);
    if table {
        section(4, b"\x01\x70\x00\x01", &mut m);
    }
    section(5, b"\x01\x00\x01", &mut m);
    if let Some(ty) = tag {
        let mut tags = vec![1, 0];
        leb(ty, &mut tags);
        section(13, &tags, &mut m);
    }
    section(7, b"\x02\x06_start\x00\x00\x06memory\x02\x00", &mut m);
    if table {
        section(9, b"\x01\x00\x41\x00\x0b\x01\x01", &mut m);
    }
    let mut start = Vec::new();
    leb(locals.len() as u64, &mut start);
    for (n, ty) in locals {
        leb(*n, &mut start);
        start.push(*ty);
    }
    start.extend_from_slice(code);
    start.push(0x0b);
    let mut bodies = vec![2];
    leb(start.len() as u64, &mut bodies);
    bodies.extend(start);
    bodies.extend_from_slice(b"\x02\x00\x0b");
    section(10, &bodies, &mut m);
    m
}

fn rep(code: &[u8], n: usize) -> Vec<u8> {
    code.repeat(n)
}

/// A read of each of the first `n` locals, which keeps each one live up to there.
fn reads(n: u64) -> Vec<u8> {
    let mut out = Vec::new();
    for i in 0..n {
        out.push(0x20);
        leb(i, &mut out);
        out.push(0x1a);
    }
    out
}

const BR_IF: &[u8] = b"\x41\x00\x0d\x00";

/// `blocks` blocks or loops (`kind`) of type 1, `(params) -> (params)`, each inside the last or
/// each after the last, around `params` copies of local 0.
fn carried(kind: u8, params: u64, blocks: usize, nested: bool) -> Vec<u8> {
    let mut code = rep(b"\x20\x00", params as usize);
    if nested {
        code.extend(rep(&[kind, 0x01], blocks));
        code.extend(rep(b"\x0b", blocks));
    } else {
        code.extend(rep(&[kind, 0x01, 0x0b], blocks));
    }
    code.extend(rep(b"\x1a", params as usize));
    module(&[(params, params)], None, false, &[(1, I32)], &code)
}

/// `count` tables, each in a block of its own inside `depth` blocks of type `ty`, each table with
/// a target at every depth. With values, the compiler adds a block for each target.
fn tables(count: usize, depth: u64, with_values: bool, locals: u64) -> Vec<u8> {
    let ty = if with_values { I32 } else { 0x40 };
    let mut table = vec![0x0e];
    leb(depth + 1, &mut table);
    for d in 0..=depth {
        leb(d, &mut table);
    }
    table.push(0);
    let mut inner = vec![0x02, ty];
    if with_values {
        inner.extend_from_slice(b"\x20\x00");
    }
    inner.extend_from_slice(b"\x20\x00");
    inner.extend(table);
    inner.push(0x0b);
    if with_values {
        inner.push(0x1a);
    }
    let mut code = rep(&[0x02, ty], depth as usize);
    code.extend(rep(&inner, count));
    if with_values {
        code.extend_from_slice(b"\x20\x00");
    }
    code.extend(rep(b"\x0b", depth as usize));
    if with_values {
        code.push(0x1a);
    }
    code.extend(reads(locals));
    module(&[], None, false, &[(locals.max(1), I32)], &code)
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
        refusal(&wv, &loops_and_locals(0, 12_501), RunOptions::default()),
        "function 0 of the WebAssembly file holds at least 25001 branches, over \
         max_wasm_branches (25000)"
    );
    assert_eq!(
        refusal(&wv, &loops_and_locals(1_001, 1_000), RunOptions::default()),
        "function 0 of the WebAssembly file holds at least 1499 branches and 1001 locals, \
         1500499 branch locals, over max_wasm_branch_locals (1500000)"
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
    let with = |bytes: Option<usize>, branches: Option<u64>, locals: Option<u64>| {
        let mut opts = RunOptions::default();
        opts.max_wasm_bytes = bytes;
        opts.max_wasm_branches = branches;
        opts.max_wasm_branch_locals = locals;
        opts.max_wasm_branch_values = None;
        opts
    };
    assert_eq!(
        refusal(&wv, &small, with(Some(100), None, None)),
        format!(
            "the WebAssembly file is {} bytes, over max_wasm_bytes (100)",
            small.len()
        )
    );
    assert!(refusal(&wv, &small, with(None, Some(9), None)).contains("max_wasm_branches (9)"));
    assert!(
        refusal(&wv, &small, with(None, None, Some(99))).contains("max_wasm_branch_locals (99)")
    );
    // Ten blocks side by side, each taking and giving two values: 10 branches, 40 values.
    let carrying = carried(0x02, 2, 10, false);
    let values = |max: Option<u64>| {
        let mut opts = with(None, None, None);
        opts.max_wasm_branch_values = max;
        opts
    };
    assert!(refusal(&wv, &carrying, values(Some(399))).contains("max_wasm_branch_values (399)"));
    assert_eq!(
        wv.run_wasm(&carrying, &["m"], values(Some(400)))
            .unwrap()
            .exit_code,
        Some(0)
    );
    for limit in [
        with(Some(0), None, None),
        with(None, Some(0), None),
        with(None, None, Some(0)),
        values(Some(0)),
    ] {
        assert!(refusal(&wv, &small, limit).contains("must be positive"));
    }
    let lifted = wv.run_wasm(&small, &["m"], with(Some(small.len()), None, None));
    assert_eq!(lifted.unwrap().exit_code, Some(0));
}

#[test]
fn the_time_a_compile_takes_counts_against_the_time_limit() {
    let wv = front_door();
    let slow = loops_and_locals(50, 500);
    let mut short = RunOptions::default();
    short.timeout = Some(Duration::from_millis(1));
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
        (Some("timeout"), None, None)
    );
    // A compiled file is kept, so a second call has the whole limit for the program.
    let again = wv
        .run_wasm(&slow, &["m"], {
            let mut opts = RunOptions::default();
            opts.timeout = Some(Duration::from_secs(30));
            opts
        })
        .unwrap();
    assert_eq!((again.stopped, again.exit_code), (None, Some(0)));
}

#[test]
fn a_file_compiled_once_runs_from_the_cache_under_stricter_limits() {
    let wv = front_door();
    let module = loops_and_locals(10, 11);
    let strict = || {
        let mut opts = RunOptions::default();
        opts.max_wasm_branch_locals = Some(99);
        opts
    };
    // On a cold cache the file is over the limit and is refused uncompiled.
    assert!(refusal(&wv, &module, strict()).contains("over max_wasm_branch_locals (99)"));
    let mut loose = RunOptions::default();
    loose.max_wasm_branch_locals = None;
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
    let mut small = RunOptions::default();
    small.max_wasm_bytes = Some(10);
    assert!(refusal(&wv, &module, small).contains("over max_wasm_bytes (10)"));
    // Another front door keeps a cache of its own, so there the file is refused again.
    assert!(refusal(&front_door(), &module, strict()).contains("max_wasm_branch_locals (99)"));
}

/// Each shape here is a small file whose compile, with no limit, takes from seconds to minutes
/// and from gigabytes to more than the machine holds. Each is refused uncompiled, by the limit
/// it is over. They are ordered from the cheapest to compile, so a build that compiled them
/// would fail at the first.
#[test]
fn each_shape_that_makes_a_compile_grow_faster_than_the_file_is_refused_uncompiled() {
    let wv = front_door();
    let loop_of_branches = |n: usize, locals: u64| {
        let mut code = b"\x03\x40".to_vec();
        code.extend(rep(BR_IF, n));
        code.push(0x0b);
        code.extend(reads(locals));
        module(&[], None, false, &[(locals.max(1), I64)], &code)
    };
    let mut no_block = rep(BR_IF, 3_000);
    no_block.extend(reads(3_000));
    let calls_of = |call: &[u8], n: usize, locals: u64, table: bool| {
        let code = rep(call, n)
            .into_iter()
            .chain(reads(locals))
            .collect::<Vec<u8>>();
        module(&[], None, table, &[(locals, I32)], &code)
    };
    let mut in_try = b"\x02\x40\x1f\x40\x01\x02\x00".to_vec();
    in_try.extend(rep(b"\x10\x01", 20_000));
    in_try.extend_from_slice(b"\x0b\x0b");
    in_try.extend(reads(5_000));
    let mut catches = b"\x02\x40".to_vec();
    let mut one = b"\x1f\x40".to_vec();
    leb(10_000, &mut one);
    one.extend(rep(b"\x02\x00", 10_000));
    one.push(0x0b);
    catches.extend(rep(&one, 10));
    catches.push(0x0b);
    let shapes: Vec<(&str, Vec<u8>, &str)> = vec![
        (
            "3,000 br_if in no block, 3,000 locals",
            module(&[], None, false, &[(3_000, I64)], &no_block),
            "branch_locals",
        ),
        (
            "1,000 nested loops of 30 values",
            carried(0x03, 30, 1_000, true),
            "branch_values",
        ),
        (
            "10,000 nested loops of 1 value",
            carried(0x03, 1, 10_000, true),
            "branch_values",
        ),
        (
            "1,000 nested blocks of 1,000 values",
            carried(0x02, 1_000, 1_000, true),
            "branch_values",
        ),
        (
            "1,000 nested loops of 100 values",
            carried(0x03, 100, 1_000, true),
            "branch_values",
        ),
        (
            "10,000 call_indirect, 1,000 locals",
            calls_of(b"\x41\x00\x11\x00\x00", 10_000, 1_000, true),
            "branch_locals",
        ),
        (
            "10,000 table.get, 1,000 locals",
            calls_of(b"\x41\x00\x25\x00\x1a", 10_000, 1_000, true),
            "branch_locals",
        ),
        (
            "20,000 calls in a try_table, 5,000 locals",
            module(&[], None, false, &[(5_000, I32)], &in_try),
            "branch_locals",
        ),
        (
            "1,000 br_table over 1,001 depths, 700 locals",
            tables(1_000, 1_000, false, 700),
            "branch_locals",
        ),
        (
            "one block of 30,000 br_if",
            loop_of_branches(30_000, 0),
            "branches",
        ),
        (
            "10 try_table of 10,000 catches",
            module(&[], None, false, &[], &catches),
            "branches",
        ),
        (
            "1,000 br_table over 1,001 depths that take a value",
            tables(1_000, 1_000, true, 0),
            "branches",
        ),
        (
            "one loop of 20,000 br_if, 20,000 locals",
            loop_of_branches(20_000, 20_000),
            "branch_locals",
        ),
        (
            "1,000 loops of 1,000 values side by side",
            carried(0x03, 1_000, 1_000, false),
            "branch_values",
        ),
        (
            "3,000 nested loops of 100 values",
            carried(0x03, 100, 3_000, true),
            "branch_values",
        ),
        (
            "1,000 nested loops of 1,000 values",
            carried(0x03, 1_000, 1_000, true),
            "branch_values",
        ),
    ];
    let began = Instant::now();
    for (shape, wasm, limit) in shapes {
        let refused = refusal(&wv, &wasm, RunOptions::default());
        assert!(
            refused.contains(&format!("over max_wasm_{limit} (")),
            "{shape}: {refused}"
        );
    }
    assert!(
        began.elapsed() < Duration::from_secs(10),
        "a refusal came after a compile"
    );
}

/// A function whose blocks, loops, and catches take and give several values is ordinary
/// WebAssembly, and it runs under the default limits.
#[test]
fn a_function_whose_blocks_carry_several_values_runs() {
    let wasm = wat::parse_str(
        r#"(module
          (type $pair (func (param i32 i32) (result i32 i32)))
          (tag $two (param i32 i32))
          (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
          (memory (export "memory") 1)
          (func $swap (param i32 i32) (result i32 i32) local.get 1 local.get 0)
          (func (export "_start") (local $i i32)
            i32.const 3
            i32.const 4
            (loop $again (type $pair)
              call $swap
              local.get $i i32.const 1 i32.add local.tee $i
              i32.const 10 i32.lt_u
              br_if $again)
            (block $caught (result i32 i32)
              (try_table (catch $two $caught) (throw $two (i32.const 5) (i32.const 6)))
              unreachable)
            i32.add
            i32.add
            i32.add
            call $exit))"#,
    )
    .unwrap();
    let done = front_door()
        .run_wasm(&wasm, &["m"], RunOptions::default())
        .unwrap();
    assert_eq!((done.stopped, done.exit_code), (None, Some(18)));
}

/// Each limit by default, at it and one over. A file at a limit runs, and a file one over is
/// refused with the limit's name and value.
#[test]
fn each_default_limit_lets_a_file_at_it_run_and_refuses_one_over() {
    let wv = front_door();
    let empty_blocks = |n: usize| rep(b"\x02\x40\x0b", n);
    let runs = |wasm: &[u8]| {
        let done = wv.run_wasm(wasm, &["m"], RunOptions::default()).unwrap();
        assert_eq!((done.stopped, done.exit_code), (None, Some(0)));
    };
    let over = |wasm: &[u8], words: &str| {
        let refused = refusal(&wv, wasm, RunOptions::default());
        assert!(refused.ends_with(words), "{refused}");
    };
    // 25,000 branches.
    runs(&module(&[], None, false, &[], &empty_blocks(25_000)));
    over(
        &module(&[], None, false, &[], &empty_blocks(25_001)),
        "over max_wasm_branches (25000)",
    );
    // 1,500 branches times 1,000 locals.
    runs(&module(
        &[],
        None,
        false,
        &[(1_000, I32)],
        &empty_blocks(1_500),
    ));
    over(
        &module(&[], None, false, &[(1_000, I32)], &empty_blocks(1_501)),
        "over max_wasm_branch_locals (1500000)",
    );
    // 5,000 branches times 6,000 values: 1,000 blocks each give 6 values, and 4,000 give none.
    let mut six = b"\x02\x01".to_vec();
    six.extend(rep(b"\x41\x00", 6));
    six.push(0x0b);
    six.extend(rep(b"\x1a", 6));
    let mut at = rep(&six, 1_000);
    at.extend(empty_blocks(4_000));
    runs(&module(&[(0, 6)], None, false, &[], &at));
    at.extend(empty_blocks(1));
    over(
        &module(&[(0, 6)], None, false, &[], &at),
        "over max_wasm_branch_values (30000000)",
    );
}

/// A run that times out reports the same result whether its time went to the compile or to the
/// program: a module compiled in this call and one compiled before end alike.
#[test]
fn a_timeout_in_the_compile_reports_what_a_timeout_in_the_program_reports() {
    let wv = front_door();
    // Slow to compile, and it never ends once it runs.
    let mut code = rep(b"\x03\x40\x41\x00\x0d\x00\x0b", 1_000);
    code.extend_from_slice(b"\x03\x40\x0c\x00\x0b");
    code.extend(reads(100));
    let wasm = module(&[], None, false, &[(100, I64)], &code);
    let with_limit = |ms: u64| {
        let mut opts = RunOptions::default();
        opts.timeout = Some(Duration::from_millis(ms));
        wv.run_wasm(&wasm, &["m"], opts).unwrap()
    };
    let mut cold = with_limit(1);
    let mut warm = with_limit(100);
    assert_eq!(
        cold.stopped.as_ref().map(StopReason::as_str),
        Some("timeout")
    );
    // The program ran when warm, so it held its memory. When cold, there was no program yet.
    assert!(warm.peak_memory_bytes > 0);
    cold.peak_memory_bytes = 0;
    warm.peak_memory_bytes = 0;
    assert_eq!(format!("{cold:?}"), format!("{warm:?}"));
}
