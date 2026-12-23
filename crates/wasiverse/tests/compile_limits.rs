#![forbid(unsafe_code)]
//! A WebAssembly file of the caller's own is compiled before it runs, and nothing stops the
//! compile. So a file over a compile limit is refused before it is compiled, and the time a
//! compile took counts against the call's time limit.

mod common;

use std::path::Path;
use std::time::{Duration, Instant};
use wasiverse::{Cache, Error, RunOptions, SessionOptions, StopReason, Wasiverse};
use wasiverse_core::wasm_limits::{DEFAULT_MAX_WASM_FUNCTION_COST, WasmLimits, check_wasm_limits};

use common::{front_door, private_dir, repo_root};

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
/// each local. Each loop is two branches, each after the last. The compiler's work on it grows
/// with its branches times its locals, and with the square of its run of branches.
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

/// A value the compiler cannot know: the first word of memory.
const UNKNOWN: &[u8] = b"\x41\x00\x28\x02\x00";

/// Local `k` changed by an unknown value.
fn change(k: u64) -> Vec<u8> {
    let mut out = vec![0x20];
    leb(k, &mut out);
    out.extend_from_slice(UNKNOWN);
    out.extend_from_slice(b"\x6a\x21");
    leb(k, &mut out);
    out
}

fn changes(n: u64) -> Vec<u8> {
    (0..n).flat_map(change).collect()
}

/// `depth` nested `if`/`else`, each arm changing the first `changed` of `locals` i32 locals.
fn nested_ifs(depth: usize, locals: u64, changed: u64) -> Vec<u8> {
    let mut code = Vec::new();
    for _ in 0..depth {
        code.extend_from_slice(UNKNOWN);
        code.extend_from_slice(b"\x04\x40");
        code.extend(changes(changed));
    }
    for _ in 0..depth {
        code.push(0x05);
        code.extend(changes(changed));
        code.push(0x0b);
    }
    code.extend(reads(locals));
    module(&[], None, false, &[(locals, I32)], &code)
}

/// One loop of `count` bulk operations `op`, each of an unknown length, with `locals` i32 locals
/// changed before it and read after it.
fn bulk(op: &[u8], count: usize, locals: u64, table: bool) -> Vec<u8> {
    let mut code = changes(locals);
    code.extend_from_slice(b"\x03\x40");
    code.extend(rep(op, count));
    code.extend_from_slice(UNKNOWN);
    code.extend_from_slice(b"\x0d\x00\x0b");
    code.extend(reads(locals));
    module(&[], None, table, &[(locals, I32)], &code)
}

/// `depth` nested loops of type `(params) -> (params)`; the innermost changes each of `locals`
/// locals and branches back to every loop.
fn nested_loops(depth: u64, params: u64, locals: u64) -> Vec<u8> {
    let mut code = rep(UNKNOWN, params as usize);
    code.extend(rep(b"\x03\x01", depth as usize));
    code.extend(changes(locals));
    for d in 0..depth {
        code.extend_from_slice(UNKNOWN);
        code.push(0x0d);
        leb(d, &mut code);
    }
    code.extend(rep(b"\x0b", depth as usize));
    code.extend(rep(b"\x1a", params as usize));
    code.extend(reads(locals));
    module(&[(params, params)], None, false, &[(locals, I32)], &code)
}

/// A module whose second function returns `results` values and holds `branches` `br_if` to its
/// own end, each carrying all of them.
fn function_results(results: u64, branches: usize) -> Vec<u8> {
    let mut m = b"\0asm\x01\0\0\0".to_vec();
    let mut types = vec![2];
    types.extend(func_type(0, 0));
    types.extend(func_type(0, results));
    section(1, &types, &mut m);
    section(3, b"\x02\x00\x01", &mut m);
    section(5, b"\x01\x00\x01", &mut m);
    section(7, b"\x02\x06_start\x00\x00\x06memory\x02\x00", &mut m);
    let mut body = vec![0];
    body.extend(rep(UNKNOWN, results as usize));
    for _ in 0..branches {
        body.extend_from_slice(UNKNOWN);
        body.extend_from_slice(b"\x0d\x00");
    }
    body.push(0x0b);
    let mut code = vec![2, 2, 0, 0x0b];
    leb(body.len() as u64, &mut code);
    code.extend(body);
    section(10, &code, &mut m);
    m
}

/// `_start` makes `params` values, then passes them through `calls` calls in a chain to function
/// 1, which takes and returns `params` values: by `call` (kind 0), by `call_ref` (kind 1), or by
/// `call_indirect` through a table that holds it (kind 2).
fn call_chain(params: u64, calls: usize, kind: u8) -> Vec<u8> {
    let mut m = b"\0asm\x01\0\0\0".to_vec();
    let mut types = vec![2];
    types.extend(func_type(0, 0));
    types.extend(func_type(params, params));
    section(1, &types, &mut m);
    section(3, b"\x02\x00\x01", &mut m);
    section(4, b"\x01\x70\x00\x01", &mut m);
    section(5, b"\x01\x00\x01", &mut m);
    section(7, b"\x02\x06_start\x00\x00\x06memory\x02\x00", &mut m);
    section(9, b"\x01\x00\x41\x00\x0b\x01\x01", &mut m);
    let call: &[u8] = match kind {
        0 => b"\x10\x01",
        1 => b"\xd2\x01\x14\x01",
        _ => b"\x41\x00\x11\x01\x00",
    };
    let mut start = vec![0];
    start.extend(rep(UNKNOWN, params as usize));
    start.extend(rep(call, calls));
    start.extend(rep(b"\x1a", params as usize));
    start.push(0x0b);
    let mut callee = vec![0];
    for i in 0..params {
        callee.push(0x20);
        leb(i, &mut callee);
    }
    callee.push(0x0b);
    let mut code = vec![2];
    leb(start.len() as u64, &mut code);
    code.extend(start);
    leb(callee.len() as u64, &mut code);
    code.extend(callee);
    section(10, &code, &mut m);
    m
}

/// A module whose second function returns `results` values through one `br_table` of `entries`
/// entries, each of which returns from the function.
fn function_results_table(results: u64, entries: u64) -> Vec<u8> {
    let mut m = b"\0asm\x01\0\0\0".to_vec();
    let mut types = vec![2];
    types.extend(func_type(0, 0));
    types.extend(func_type(0, results));
    section(1, &types, &mut m);
    section(3, b"\x02\x00\x01", &mut m);
    section(5, b"\x01\x00\x01", &mut m);
    section(7, b"\x02\x06_start\x00\x00\x06memory\x02\x00", &mut m);
    let mut body = vec![0];
    body.extend(rep(UNKNOWN, results as usize + 1));
    body.push(0x0e);
    leb(entries, &mut body);
    body.extend(std::iter::repeat_n(0, entries as usize + 1));
    body.push(0x0b);
    let mut code = vec![2, 2, 0, 0x0b];
    leb(body.len() as u64, &mut code);
    code.extend(body);
    section(10, &code, &mut m);
    m
}

fn refusal(wv: &Wasiverse, wasm: &[u8], opts: RunOptions) -> String {
    match wv.run_wasm(wasm, &["m"], opts) {
        Err(Error::Invalid { message }) => message,
        other => panic!("not refused as invalid: {other:?}"),
    }
}

fn cost_limit(max: Option<u64>) -> RunOptions {
    let mut opts = RunOptions::default();
    opts.max_wasm_function_cost = max;
    opts
}

#[test]
fn a_file_over_a_compile_limit_is_refused_before_it_is_compiled() {
    let wv = front_door();
    let began = Instant::now();
    assert_eq!(
        refusal(&wv, &loops_and_locals(0, 12_501), RunOptions::default()),
        "function 0 of the WebAssembly file has an estimated compile cost of at least 1001, over \
         max_wasm_function_cost (1000), mostly from 20617 branches that follow one another"
    );
    assert_eq!(
        refusal(&wv, &loops_and_locals(3_000, 3_000), RunOptions::default()),
        "function 0 of the WebAssembly file has an estimated compile cost of at least 1001, over \
         max_wasm_function_cost (1000), mostly from 1496 branches across 3000 locals"
    );
    assert!(
        began.elapsed() < Duration::from_secs(5),
        "a refusal came after a compile"
    );
}

#[test]
fn each_compile_limit_is_an_option_that_none_lifts() {
    let wv = front_door();
    let small = loops_and_locals(10, 1_000);
    let with = |bytes: Option<usize>, cost: Option<u64>| {
        let mut opts = cost_limit(cost);
        opts.max_wasm_bytes = bytes;
        opts
    };
    assert_eq!(
        refusal(&wv, &small, with(Some(100), None)),
        format!(
            "the WebAssembly file is {} bytes, over max_wasm_bytes (100)",
            small.len()
        )
    );
    assert!(refusal(&wv, &small, with(None, Some(1))).contains("over max_wasm_function_cost (1)"));
    for limit in [with(Some(0), None), with(None, Some(0))] {
        assert!(refusal(&wv, &small, limit).contains("must be positive"));
    }
    let lifted = wv.run_wasm(&small, &["m"], with(Some(small.len()), None));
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
    let module = loops_and_locals(10, 1_000);
    let strict = || cost_limit(Some(1));
    // On a cold cache the file is over the limit and is refused uncompiled.
    assert!(refusal(&wv, &module, strict()).contains("over max_wasm_function_cost (1)"));
    assert_eq!(
        wv.run_wasm(&module, &["m"], cost_limit(None))
            .unwrap()
            .exit_code,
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
    assert!(refusal(&front_door(), &module, strict()).contains("max_wasm_function_cost (1)"));
}

/// A function over the default that compiles at once with the limit lifted: its branches follow a
/// return, so the compiler skips them.
fn many_branches() -> Vec<u8> {
    let mut code = b"\x0f".to_vec();
    code.extend(rep(BR_IF, 30_000));
    module(&[], None, false, &[(1, I32)], &code)
}

/// A catalog of the caller's own names programs wasiverse has never measured, so each is held to
/// the limits a file of the caller's own is, by a run's options or by the defaults. A program
/// compiled before is not: a run of it compiles nothing.
#[test]
fn a_program_of_another_catalog_is_held_to_the_compile_limits_until_it_is_compiled() {
    let store = tempfile::TempDir::new().unwrap();
    let costly = many_branches();
    let small = loops_and_locals(10, 1_000);
    let programs: Vec<String> = [("costly", &costly), ("small", &small)]
        .into_iter()
        .map(|(name, wasm)| {
            common::install(store.path(), name, wasm);
            common::program_toml(name, "", "plain", wasm)
        })
        .collect();
    let cache = store.path().join("cache");
    private_dir(&cache);
    let door = || {
        let mut o = common::options(store.path());
        o.catalog = Some(common::catalog(&programs));
        o.cache = Cache::Folder(cache.clone());
        Wasiverse::with_options(o).unwrap()
    };
    let refused = |wv: &Wasiverse, name: &str, opts: RunOptions| match wv.run(name, &[], opts) {
        Err(Error::Invalid { message }) => message,
        other => panic!("{name} was not refused as invalid: {other:?}"),
    };
    let sized = |max: Option<usize>| {
        let mut opts = cost_limit(None);
        opts.max_wasm_bytes = max;
        opts
    };
    let wv = door();
    assert_eq!(
        refused(&wv, "costly", RunOptions::default()),
        "function 0 of the WebAssembly file has an estimated compile cost of at least 1001, over \
         max_wasm_function_cost (1000), mostly from 22216 branches that follow one another"
    );
    assert!(refused(&wv, "small", cost_limit(Some(1))).contains("max_wasm_function_cost (1)"));
    assert_eq!(
        refused(&wv, "small", sized(Some(100))),
        format!(
            "the WebAssembly file is {} bytes, over max_wasm_bytes (100)",
            small.len()
        )
    );
    for zero in [sized(Some(0)), cost_limit(Some(0))] {
        assert!(refused(&wv, "small", zero).contains("must be positive"));
    }
    assert_eq!(std::fs::read_dir(&cache).unwrap().count(), 0);
    let lifted = wv.run("costly", &[], sized(None)).unwrap();
    assert_eq!(lifted.exit_code, Some(0));
    for wv in [wv, door()] {
        let again = wv.run("costly", &[], cost_limit(Some(1))).unwrap();
        assert_eq!(again.exit_code, Some(0));
    }
}

#[test]
fn a_session_of_another_catalogs_program_is_held_to_the_default_compile_limits() {
    let store = tempfile::TempDir::new().unwrap();
    let costly = many_branches();
    common::install(store.path(), "costly", &costly);
    let program = common::program_toml("costly", "sessions = true", "reactor", &costly);
    let wv = common::catalog_door(store.path(), &[program]);
    match wv.open_session("costly", SessionOptions::default()) {
        Err(Error::Invalid { message }) => {
            assert!(
                message.contains("over max_wasm_function_cost (1000)"),
                "{message}"
            );
        }
        other => panic!("not refused as invalid: {:?}", other.err()),
    }
}

/// Each shape here is a small file whose compile, with no limit, takes from a second to minutes
/// and from hundreds of MiB to more than the machine holds. Each is refused at the default
/// before it is compiled, in under a second, and the refusal names what its estimate is mostly
/// from. The first group and the second are each ordered from the cheapest to compile, so a
/// build that compiled them would fail at the first of each.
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
    let mut block_results = b"\x02\x01".to_vec();
    block_results.extend(rep(UNKNOWN, 1_000));
    block_results.extend(rep(b"\x41\x00\x28\x02\x00\x0d\x00", 12_000));
    block_results.push(0x0b);
    block_results.extend(rep(b"\x1a", 1_000));
    let mut grow = UNKNOWN.to_vec();
    grow.extend_from_slice(b"\x40\x00\x1a");
    let mut grown = rep(&grow, 95_000);
    grown.extend(rep(b"\x02\x7f\x41\x00\x0b\x1a", 2_000));
    let mut table_copy = b"\x41\x00\x41\x00".to_vec();
    table_copy.extend_from_slice(UNKNOWN);
    table_copy.extend_from_slice(b"\xfc\x0e\x00\x00");
    let mut table_fill = b"\x41\x00\xd0\x70".to_vec();
    table_fill.extend_from_slice(UNKNOWN);
    table_fill.extend_from_slice(b"\xfc\x11\x00");
    let shapes: Vec<(&str, Vec<u8>, &str)> = vec![
        (
            "3,000 br_if in no block, 3,000 locals",
            module(&[], None, false, &[(3_000, I64)], &no_block),
            "branches across 3000 locals",
        ),
        (
            "1,000 nested loops of 30 values",
            carried(0x03, 30, 1_000, true),
            "blocks that carry",
        ),
        (
            "2,000 memory.grow of unknown sizes in a loop, 1,400 locals",
            bulk(&grow, 2_000, 1_400, false),
            "branches across 1400 locals",
        ),
        (
            "1,000 table.fill of unknown lengths in a loop, 1,400 locals",
            bulk(&table_fill, 1_000, 1_400, true),
            "branches across 1400 locals",
        ),
        (
            "2,000 nested if and else, each arm changing 1 local",
            nested_ifs(2_000, 1, 1),
            "nested ifs",
        ),
        (
            "250 nested if and else, each arm changing 59 locals",
            nested_ifs(250, 59, 59),
            "nested ifs",
        ),
        (
            "a block of 1,000 values and 12,000 br_if that carry them",
            module(&[(0, 1_000)], None, false, &[], &block_results),
            "values carried by",
        ),
        (
            "a function of 1,000 results and 12,000 br_if to its end",
            function_results(1_000, 12_000),
            "values carried by",
        ),
        (
            "1,000 nested loops, the innermost changing 749 locals",
            nested_loops(1_000, 0, 749),
            "locals joined where blocks end",
        ),
        (
            "600 nested loops of 20 values, the innermost changing 1,249 locals",
            nested_loops(600, 20, 1_249),
            "locals joined where blocks end",
        ),
        (
            "10,000 nested loops of 1 value",
            carried(0x03, 1, 10_000, true),
            "blocks that carry",
        ),
        (
            "1,000 nested blocks of 1,000 values",
            carried(0x02, 1_000, 1_000, true),
            "blocks that carry",
        ),
        (
            "1,000 nested loops of 100 values",
            carried(0x03, 100, 1_000, true),
            "blocks that carry",
        ),
        (
            "10,000 call_indirect, 1,000 locals",
            calls_of(b"\x41\x00\x11\x00\x00", 10_000, 1_000, true),
            "branches across 1000 locals",
        ),
        (
            "10,000 table.get, 1,000 locals",
            calls_of(b"\x41\x00\x25\x00\x1a", 10_000, 1_000, true),
            "branches across 1000 locals",
        ),
        (
            "1,000 table.copy of unknown lengths in a loop, 1,400 locals",
            bulk(&table_copy, 1_000, 1_400, true),
            "branches across 1400 locals",
        ),
        (
            "20,000 calls in a try_table, 5,000 locals",
            module(&[], None, false, &[(5_000, I32)], &in_try),
            "branches across 5000 locals",
        ),
        (
            "1,000 br_table over 1,001 depths, 700 locals",
            tables(1_000, 1_000, false, 700),
            "branches",
        ),
        (
            "one block of 30,000 br_if",
            loop_of_branches(30_000, 0),
            "branches",
        ),
        (
            "10 try_table of 10,000 catches",
            module(&[], None, false, &[], &catches),
            "catch clauses",
        ),
        (
            "1,000 br_table over 1,001 depths that take a value",
            tables(1_000, 1_000, true, 0),
            "branches",
        ),
        (
            "one loop of 20,000 br_if, 20,000 locals",
            loop_of_branches(20_000, 20_000),
            "branches across 20000 locals",
        ),
        (
            "1,000 loops of 1,000 values side by side",
            carried(0x03, 1_000, 1_000, false),
            "blocks that carry",
        ),
        (
            "3,000 nested loops of 100 values",
            carried(0x03, 100, 3_000, true),
            "blocks that carry",
        ),
        (
            "1,000 nested loops of 1,000 values",
            carried(0x03, 1_000, 1_000, true),
            "blocks that carry",
        ),
        (
            "300,000 calls of a function that takes and returns nothing",
            calls_of(b"\x10\x01", 300_000, 1, false),
            "values passed to and returned by calls",
        ),
        (
            "a function of 1,000 results and a br_table of 65,520 entries that return",
            function_results_table(1_000, 65_520),
            "values carried by",
        ),
        (
            "30,000 ifs in a row",
            module(
                &[],
                None,
                false,
                &[],
                &rep(b"\x41\x00\x28\x02\x00\x04\x40\x0b", 30_000),
            ),
            "branches that follow one another",
        ),
        (
            "1,000 call_ref in a chain, each passing and returning 1,000 values",
            call_chain(1_000, 1_000, 1),
            "values passed to and returned by calls",
        ),
        (
            "1,000 call_indirect in a chain, each passing and returning 1,000 values",
            call_chain(1_000, 1_000, 2),
            "values passed to and returned by calls",
        ),
        (
            "1,000 calls in a chain, each passing and returning 1,000 values",
            call_chain(1_000, 1_000, 0),
            "values passed to and returned by calls",
        ),
        (
            "8,500 nested choices of one value, each arm with its own",
            choices(0, 8_500, true),
            "blocks that carry",
        ),
        (
            "20,000 choices of one value side by side, after 60,000 blocks",
            choices(60_000, 20_000, false),
            "blocks that carry",
        ),
        (
            "20 blocks of 1,000 values side by side, after 60,000 blocks",
            late_values(60_000, 20),
            "blocks that carry",
        ),
        (
            "18,000 loops of one value side by side",
            module(&[], None, false, &[], &rep(&loop_of_one_value(), 18_000)),
            "blocks that carry",
        ),
        (
            "a br_table of 130 cases, each with 170 loops of one value",
            loops_in_cases(130, 170),
            "blocks that carry",
        ),
        (
            "100,000 empty try_table blocks side by side",
            module(&[], None, false, &[], &rep(b"\x1f\x40\x00\x0b", 100_000)),
            "try_table blocks",
        ),
        (
            "200,000 empty loops side by side",
            module(&[], None, false, &[], &rep(b"\x03\x40\x0b", 200_000)),
            "branches",
        ),
        (
            "95,000 memory.grow, then 2,000 blocks of one value",
            module(&[], None, false, &[], &grown),
            "branches",
        ),
        (
            "60,000 reads and writes of a reference, then 2,000 blocks of one value",
            references(0, 60_000, 2_000),
            "branches",
        ),
        (
            "1,000,000 globals that hold references",
            references(999_999, 0, 0),
            "globals that hold references",
        ),
    ];
    for (shape, wasm, from) in shapes {
        let began = Instant::now();
        let refused = refusal(&wv, &wasm, RunOptions::default());
        assert!(
            refused.contains("over max_wasm_function_cost (1000), mostly from ")
                && refused.contains(from),
            "{shape}: {refused}"
        );
        assert!(
            began.elapsed() < Duration::from_secs(1),
            "{shape}: the refusal took {:?}",
            began.elapsed()
        );
    }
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

/// The default limit, at it and one over. A file at it runs, and a file one over is refused
/// with the limit's name and value.
#[test]
fn the_default_limit_lets_a_file_at_it_run_and_refuses_one_over() {
    let wv = front_door();
    // A run of br_if after a return counts as a run of live ones would, and the compiler skips
    // code no path reaches, so a file at the default compiles at once: 22,249 of them estimate
    // 1,000.
    let dead_run = |n: usize| {
        let mut code = vec![0x0f];
        code.extend(rep(BR_IF, n));
        module(&[], None, false, &[], &code)
    };
    let done = wv
        .run_wasm(&dead_run(22_249), &["m"], RunOptions::default())
        .unwrap();
    assert_eq!((done.stopped, done.exit_code), (None, Some(0)));
    assert_eq!(
        refusal(&wv, &dead_run(22_250), RunOptions::default()),
        "function 0 of the WebAssembly file has an estimated compile cost of at least 1001, over \
         max_wasm_function_cost (1000), mostly from 22250 branches that follow one another"
    );
}

/// The refusal names a function by its index in the file, the functions it imports counted.
#[test]
fn the_refusal_names_a_function_as_the_file_numbers_it() {
    let mut branches = "(br_if 0 (i32.const 0))".repeat(30_000);
    branches.insert_str(0, "(func ");
    branches.push(')');
    let wasm = wat::parse_str(format!(
        r#"(module
          (import "wasi_snapshot_preview1" "proc_exit" (func (param i32)))
          (import "wasi_snapshot_preview1" "sched_yield" (func (result i32)))
          (memory (export "memory") 1)
          (func (export "_start"))
          {branches})"#
    ))
    .unwrap();
    let refused = refusal(&front_door(), &wasm, RunOptions::default());
    assert!(
        refused.starts_with("function 3 of the WebAssembly file "),
        "{refused}"
    );
}

/// A loop that gives one value, loaded inside it, which is then dropped.
fn loop_of_one_value() -> Vec<u8> {
    [&b"\x03\x7f"[..], UNKNOWN, b"\x0b\x1a"].concat()
}

/// A `br_table` of `cases` cases, each of `loops` loops of one value side by side. No case runs
/// after another, so the run of branches is short and only the loops' values cost.
fn loops_in_cases(cases: usize, loops: usize) -> Vec<u8> {
    let mut code = b"\x02\x40".to_vec();
    code.extend(rep(b"\x02\x40", cases));
    code.extend_from_slice(UNKNOWN);
    code.push(0x0e);
    leb(cases as u64 - 1, &mut code);
    for case in 0..cases as u64 {
        leb(case, &mut code);
    }
    for case in 0..cases {
        code.push(0x0b);
        code.extend(rep(&loop_of_one_value(), loops));
        code.push(0x0c);
        leb((cases - 1 - case) as u64, &mut code);
    }
    code.push(0x0b);
    module(&[], None, false, &[], &code)
}

/// `count` choices of one value, each an `if` with an `else`, side by side or one inside the
/// first arm of another, after `before` empty blocks. A value nothing else can work out is loaded
/// in each arm.
fn choices(before: usize, count: usize, nested: bool) -> Vec<u8> {
    let mut code = rep(b"\x02\x40\x0b", before);
    let mut open = UNKNOWN.to_vec();
    open.extend_from_slice(b"\x04\x7f");
    let mut close = UNKNOWN.to_vec();
    close.push(0x05);
    close.extend_from_slice(UNKNOWN);
    close.push(0x0b);
    if nested {
        code.extend(rep(&open, count));
        code.extend_from_slice(b"\x41\x00");
        code.extend(rep(&[&b"\x1a"[..], &close].concat(), count));
        code.push(0x1a);
    } else {
        code.extend(rep(&[&open, &close, &b"\x1a"[..]].concat(), count));
    }
    module(&[], None, false, &[], &code)
}

/// A module with `globals` globals more than one that hold a reference the engine counts, whose
/// `_start` reads and writes one of them `count` times, then ends `values` blocks of one value.
fn references(globals: usize, count: usize, values: usize) -> Vec<u8> {
    let wat = format!(
        r#"(module (global $r (mut externref) (ref.null extern)) {} (memory (export "memory") 1)
          (func (export "_start") {} {}))"#,
        "(global externref (ref.null extern))".repeat(globals),
        "(global.set $r (global.get $r))".repeat(count),
        "(drop (block (result i32) (i32.const 0)))".repeat(values),
    );
    wat::parse_str(wat).unwrap()
}

/// `count` blocks side by side that each give 1,000 values, after `before` empty blocks.
fn late_values(before: usize, count: usize) -> Vec<u8> {
    let mut code = rep(b"\x02\x40\x0b", before);
    let mut block = b"\x02\x01".to_vec();
    block.extend(rep(b"\x41\x00", 1_000));
    block.push(0x0b);
    block.extend(rep(b"\x1a", 1_000));
    code.extend(rep(&block, count));
    module(&[(0, 1_000)], None, false, &[], &code)
}

/// A generated lexer's shape, as a parser generator writes one: a loop around one `br_table` over
/// `states` states, and in each state's case, `advances` tests of the character that each set
/// the next state and go back to the loop, and `choices` choices of a value written as an `if`.
fn lexer(states: usize, advances: usize, choices: usize) -> String {
    let mut code = String::from("(module (func (export \"lex\") (param $c i32) (result i32)");
    code.push_str(" (local $state i32) (local $out i32) loop $next block $done");
    code.push_str(&" block".repeat(states));
    code.push_str(" local.get $state br_table");
    for i in 0..=states {
        code.push_str(&format!(" {i}"));
    }
    for i in 0..states {
        // After the end of block i, blocks i + 1 and on are still open, then $done.
        let done = states - i - 1;
        code.push_str(" end");
        for a in 0..advances {
            code.push_str(&format!(
                " local.get $c i32.const {} i32.eq if i32.const {} local.set $state br {} end",
                i + a,
                (i * 7 + a) % states,
                done + 2
            ));
        }
        for v in 0..choices {
            code.push_str(&format!(
                " local.get $c i32.const {v} i32.gt_u if (result i32) i32.const {i} else \
                 i32.const {v} end local.set $out"
            ));
        }
        code.push_str(&format!(" br {done}"));
    }
    code.push_str(" end end local.get $out))");
    code
}

/// An interpreter's main loop: a `br_table` over 256 opcodes, and in each opcode's case, reads
/// and writes of a few of `locals` locals, a call, and a branch back to the dispatch.
fn interpreter(locals: usize) -> String {
    let mut code = String::from(
        "(module (func $op (param i32 i32) (result i32) local.get 0 local.get 1 i32.add) \
         (memory 1) (func (export \"run\") (param $pc i32) (result i32)",
    );
    code.push_str(&format!(" (local {})", "i32 ".repeat(locals)));
    code.push_str(" loop $dispatch block $halt");
    code.push_str(&" block".repeat(256));
    code.push_str(" local.get $pc i32.load8_u br_table");
    for i in 0..=256 {
        code.push_str(&format!(" {i}"));
    }
    for i in 0..256 {
        let halt = 256 - i - 1;
        let (a, b, c) = (1 + i % locals, 1 + (i * 3) % locals, 1 + (i * 5) % locals);
        code.push_str(&format!(
            " end local.get {a} local.get {b} call $op local.set {c} \
             local.get {c} local.get {a} i32.mul local.set {b} \
             local.get $pc i32.const 1 i32.add local.set $pc br {}",
            halt + 1
        ));
    }
    code.push_str(" end local.get 1 return end unreachable))");
    code
}

/// Real programs of the shapes compilers write, at the size of the largest found: a generated
/// lexer's state machine, of a parser for a large language, and an interpreter's main loop.
/// Each estimates under a third of the default, so a file of such code passes it with room.
#[test]
fn real_shaped_functions_estimate_under_a_third_of_the_default() {
    let room = WasmLimits {
        max_bytes: None,
        max_function_cost: Some(DEFAULT_MAX_WASM_FUNCTION_COST / 3),
    };
    for (name, wat) in [
        ("a lexer of 2,000 states", lexer(2_000, 8, 6)),
        ("an interpreter loop with 80 locals", interpreter(80)),
    ] {
        let wasm = wat::parse_str(&wat).unwrap_or_else(|e| panic!("{name}: {e}"));
        assert_eq!(check_wasm_limits(&wasm, &room), Ok(()), "{name}");
    }
}

/// Every function of every program in the built-in catalog has an estimate under a third of the
/// default, so each passes it with at least twice its estimate to spare. A program's files are
/// looked for where this tree keeps them, Python's in `build/artifacts` and every other program's in
/// `build/guests`, and then in the default store (`$WASIVERSE_STORE`, else the platform's). The test
/// names each program it found, and fails on any program it could not find.
#[test]
#[ignore = "needs the catalog's programs staged or installed; run with --ignored where they are"]
fn the_programs_wasiverse_ships_pass_the_default_with_room() {
    let build = repo_root().join("build");
    let store = Wasiverse::default_store_folder().ok();
    let room = WasmLimits {
        max_bytes: None,
        max_function_cost: Some(DEFAULT_MAX_WASM_FUNCTION_COST / 3),
    };
    let catalog = wasiverse_catalog::CatalogManifest::embedded().unwrap();
    let mut missing = Vec::new();
    for program in &catalog.programs {
        let tag = program
            .release_tag
            .as_deref()
            .unwrap_or(&catalog.release_tag);
        let mut found = Vec::new();
        for file in &program.files {
            if !file.local_path.ends_with(".wasm") {
                continue;
            }
            let staged = if program.name == "python" {
                build.join("artifacts").join(&file.asset_name)
            } else {
                let name = Path::new(&file.local_path).file_name().unwrap();
                build.join("guests").join(name)
            };
            let stored = store.as_ref().map(|s| s.join(tag).join(&file.local_path));
            if let Some(path) = [Some(staged), stored]
                .into_iter()
                .flatten()
                .find(|p| p.is_file())
            {
                let wasm = std::fs::read(&path).unwrap();
                let name = format!("{} ({})", program.name, path.display());
                assert_eq!(check_wasm_limits(&wasm, &room), Ok(()), "{name}");
                found.push(file.local_path.clone());
            }
        }
        if found.is_empty() {
            missing.push(program.name.clone());
        } else {
            eprintln!("{} passes with room: {}", program.name, found.join(", "));
        }
    }
    assert!(
        missing.is_empty(),
        "no file found for {}",
        missing.join(", ")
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
