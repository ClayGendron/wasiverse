#![forbid(unsafe_code)]
//! What a WebAssembly file of the caller's own may hold before it is compiled.
//!
//! Compiling runs before the program does, and nothing stops it: not the time limit, not the
//! memory limit, not a cancel. A file is trusted to compile. These bounds are what a cheap read of
//! the file can refuse before the compiler sees it. They bound the file's size, and the three
//! measures of one function that make the compiler's work grow faster than the function does:
//! its branches, its branches times its locals, and its branches times the values its blocks
//! carry. They bound one function's compile. They do not bound a file's: a file of many
//! functions, each under the bounds, still takes time and memory in proportion to its size.
//!
//! A branch is a place where the compiled function may jump, so where its code splits into
//! another block: each `block`, `loop`, `if`, `else`, and `try_table`, each catch of a
//! `try_table`, each `br`, `br_if`, `br_on_null`, and `br_on_non_null`, each distinct target of a
//! `br_table`, each `call_indirect` and `table.get` (each checks a table filled on first use), and
//! each call or throw inside a `try_table` that catches. The compiler's work on a function grows
//! with the square of its branches, and with its branches times the values live across them:
//! its locals, and the values its blocks take and give.

use wasmparser::{BlockType, Catch, CompositeInnerType, Operator, Parser, Payload, TypeRef};
use wasmparser::{FunctionBody, WasmFeatures};

/// The largest WebAssembly file a call compiles by default: 128 MiB. The largest program
/// wasiverse ships, Python, is about 119 MB.
pub const DEFAULT_MAX_WASM_BYTES: usize = 128 * 1024 * 1024;

/// The most branches one function may hold by default. The largest count in the Python
/// wasiverse ships is 13,508.
pub const DEFAULT_MAX_WASM_BRANCHES: u64 = 25_000;

/// The most branch locals one function may hold by default: its branches times its locals, its
/// parameters among them. The largest in the Python wasiverse ships is 837,338.
pub const DEFAULT_MAX_WASM_BRANCH_LOCALS: u64 = 1_500_000;

/// The most branch values one function may hold by default: its branches times the values its
/// blocks carry, which are the values each `block`, `loop`, `if`, and `try_table` takes and gives
/// and the values each catch receives. The largest in the Python wasiverse ships is about 19.3
/// million.
pub const DEFAULT_MAX_WASM_BRANCH_VALUES: u64 = 30_000_000;

/// The engine refuses a file with more types, functions, or tags than these before it compiles
/// any of it. The read keeps one entry for each, so it stops at these counts and leaves the file
/// to that refusal, which keeps its own memory small whatever the file declares.
const MAX_TYPES: usize = 1_000_000;
const MAX_FUNCTIONS: usize = 1_000_000;
const MAX_TAGS: usize = 1_000_000;

/// The bounds a file of the caller's own is held to before it is compiled. `None` lifts one.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WasmLimits {
    pub max_bytes: Option<usize>,
    pub max_branches: Option<u64>,
    pub max_branch_locals: Option<u64>,
    pub max_branch_values: Option<u64>,
}

impl Default for WasmLimits {
    fn default() -> Self {
        Self {
            max_bytes: Some(DEFAULT_MAX_WASM_BYTES),
            max_branches: Some(DEFAULT_MAX_WASM_BRANCHES),
            max_branch_locals: Some(DEFAULT_MAX_WASM_BRANCH_LOCALS),
            max_branch_values: Some(DEFAULT_MAX_WASM_BRANCH_VALUES),
        }
    }
}

/// One function's measures, as the read found them.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Measures {
    pub(crate) branches: u64,
    pub(crate) locals: u64,
    pub(crate) values: u64,
}

/// Refuse `wasm` when it is over one of `limits`, with a message that names the limit. A file the
/// read cannot parse is left to the compiler, which refuses it on the same parser before it
/// compiles any of it. A function body the read cannot parse to its end is measured as far as it
/// was read, and the read goes on to the next.
pub fn check_wasm_limits(wasm: &[u8], limits: &WasmLimits) -> Result<(), String> {
    if let Some(max) = limits.max_bytes
        && wasm.len() > max
    {
        return Err(format!(
            "the WebAssembly file is {} bytes, over max_wasm_bytes ({max})",
            wasm.len()
        ));
    }
    if limits.max_branches.is_none()
        && limits.max_branch_locals.is_none()
        && limits.max_branch_values.is_none()
    {
        return Ok(());
    }
    measure_functions(wasm, limits, &mut |_, _| {})
}

/// The tables of a file the read keeps: each function type's parameter and result counts, the
/// type of each function the file defines, and each tag's parameter count.
#[derive(Default)]
struct Tables {
    types: Vec<(u32, u32)>,
    defined: Vec<u32>,
    tags: Vec<u32>,
}

impl Tables {
    fn func_type(&self, index: u32) -> (u32, u32) {
        self.types.get(index as usize).copied().unwrap_or((0, 0))
    }

    fn tag_params(&self, index: u32) -> u64 {
        self.tags.get(index as usize).copied().map_or(0, u64::from)
    }
}

/// Measure each function `wasm` defines, in the order of its bodies, and hand each one that is
/// under `limits` to `each`. A function is refused as soon as its count passes a limit, so the
/// read keeps no more of it than the limits allow.
pub(crate) fn measure_functions(
    wasm: &[u8],
    limits: &WasmLimits,
    each: &mut dyn FnMut(usize, Measures),
) -> Result<(), String> {
    let mut parser = Parser::new(0);
    parser.set_features(WasmFeatures::all());
    let mut tables = Tables::default();
    let mut body = 0usize;
    for payload in parser.parse_all(wasm) {
        let Ok(payload) = payload else {
            return Ok(());
        };
        match payload {
            Payload::TypeSection(reader) => {
                for group in reader.into_iter().flatten() {
                    for sub in group.into_types() {
                        if tables.types.len() >= MAX_TYPES {
                            return Ok(());
                        }
                        let counts = match sub.composite_type.inner {
                            CompositeInnerType::Func(ref f) => {
                                (f.params().len() as u32, f.results().len() as u32)
                            }
                            _ => (0, 0),
                        };
                        tables.types.push(counts);
                    }
                }
            }
            Payload::ImportSection(reader) => {
                for import in reader.into_imports().flatten() {
                    if let TypeRef::Tag(tag) = import.ty {
                        if tables.tags.len() >= MAX_TAGS {
                            return Ok(());
                        }
                        let params = tables.func_type(tag.func_type_idx).0;
                        tables.tags.push(params);
                    }
                }
            }
            Payload::FunctionSection(reader) => {
                for ty in reader.into_iter().flatten() {
                    if tables.defined.len() >= MAX_FUNCTIONS {
                        return Ok(());
                    }
                    tables.defined.push(ty);
                }
            }
            Payload::TagSection(reader) => {
                for tag in reader.into_iter().flatten() {
                    if tables.tags.len() >= MAX_TAGS {
                        return Ok(());
                    }
                    let params = tables.func_type(tag.func_type_idx).0;
                    tables.tags.push(params);
                }
            }
            Payload::CodeSectionEntry(entry) => {
                let own = tables
                    .defined
                    .get(body)
                    .map_or((0, 0), |t| tables.func_type(*t));
                let measured = measure(body, &entry, u64::from(own.0), &tables, limits)?;
                each(body, measured);
                body += 1;
            }
            _ => {}
        }
    }
    Ok(())
}

/// One open block of a function body, as the read keeps it.
struct Frame {
    /// The last `br_table` that counted this block as its target, so a table counts each
    /// target once.
    table: u64,
    /// This is a `try_table` that catches, so a call or a throw inside it may jump.
    catches: bool,
}

fn block_values(tables: &Tables, ty: BlockType) -> u64 {
    match ty {
        BlockType::Empty => 0,
        BlockType::Type(_) => 1,
        BlockType::FuncType(index) => {
            let (params, results) = tables.func_type(index);
            u64::from(params) + u64::from(results)
        }
    }
}

fn measure(
    index: usize,
    entry: &FunctionBody<'_>,
    params: u64,
    tables: &Tables,
    limits: &WasmLimits,
) -> Result<Measures, String> {
    let mut m = Measures {
        locals: params,
        ..Measures::default()
    };
    if let Ok(reader) = entry.get_locals_reader() {
        for local in reader {
            let Ok((count, _)) = local else { break };
            m.locals = m.locals.saturating_add(u64::from(count));
        }
    }
    let Ok(mut ops) = entry.get_operators_reader() else {
        return Ok(m);
    };
    // The function's own body is the outermost block a branch may target.
    let mut frames = vec![Frame {
        table: 0,
        catches: false,
    }];
    let mut catching = 0u64;
    let mut tables_seen = 0u64;
    while !ops.eof() {
        let Ok(op) = ops.read() else { break };
        let (branches, values) = match op {
            Operator::Block { blockty }
            | Operator::Loop { blockty }
            | Operator::If { blockty }
            | Operator::Try { blockty } => {
                frames.push(Frame {
                    table: 0,
                    catches: false,
                });
                (1, block_values(tables, blockty))
            }
            Operator::TryTable { try_table } => {
                let mut values = block_values(tables, try_table.ty);
                for catch in &try_table.catches {
                    values += match *catch {
                        Catch::One { tag, .. } => tables.tag_params(tag),
                        Catch::OneRef { tag, .. } => tables.tag_params(tag) + 1,
                        Catch::All { .. } => 0,
                        Catch::AllRef { .. } => 1,
                    };
                }
                let catches = !try_table.catches.is_empty();
                catching += u64::from(catches);
                frames.push(Frame { table: 0, catches });
                (1 + try_table.catches.len() as u64, values)
            }
            Operator::End | Operator::Delegate { .. } => {
                if let Some(frame) = frames.pop() {
                    catching -= u64::from(frame.catches);
                }
                (0, 0)
            }
            Operator::Else
            | Operator::Catch { .. }
            | Operator::CatchAll
            | Operator::Br { .. }
            | Operator::BrIf { .. }
            | Operator::BrOnNull { .. }
            | Operator::BrOnNonNull { .. }
            | Operator::BrOnCast { .. }
            | Operator::BrOnCastFail { .. }
            | Operator::TableGet { .. }
            | Operator::ReturnCallIndirect { .. } => (1, 0),
            Operator::BrTable { targets } => {
                tables_seen += 1;
                let mut distinct = 0u64;
                let depths = targets
                    .targets()
                    .chain(std::iter::once(Ok(targets.default())));
                for depth in depths {
                    let Ok(depth) = depth else { break };
                    match frames.len().checked_sub(1 + depth as usize) {
                        Some(i) if frames[i].table != tables_seen => {
                            frames[i].table = tables_seen;
                            distinct += 1;
                        }
                        Some(_) => {}
                        None => distinct += 1,
                    }
                }
                (distinct, 0)
            }
            Operator::CallIndirect { .. } => (1 + u64::from(catching > 0), 0),
            Operator::Call { .. }
            | Operator::CallRef { .. }
            | Operator::Throw { .. }
            | Operator::ThrowRef => (u64::from(catching > 0), 0),
            _ => (0, 0),
        };
        if branches == 0 && values == 0 {
            continue;
        }
        m.branches = m.branches.saturating_add(branches);
        m.values = m.values.saturating_add(values);
        over(index, m, limits)?;
    }
    Ok(m)
}

fn over(index: usize, m: Measures, limits: &WasmLimits) -> Result<(), String> {
    if let Some(max) = limits.max_branches
        && m.branches > max
    {
        return Err(format!(
            "function {index} of the WebAssembly file holds at least {} branches, over \
             max_wasm_branches ({max})",
            m.branches
        ));
    }
    let locals = m.branches.saturating_mul(m.locals);
    if let Some(max) = limits.max_branch_locals
        && locals > max
    {
        return Err(format!(
            "function {index} of the WebAssembly file holds at least {} branches and {} locals, \
             {locals} branch locals, over max_wasm_branch_locals ({max})",
            m.branches, m.locals
        ));
    }
    let values = m.branches.saturating_mul(m.values);
    if let Some(max) = limits.max_branch_values
        && values > max
    {
        return Err(format!(
            "function {index} of the WebAssembly file holds at least {} branches and {} values \
             its blocks carry, {values} branch values, over max_wasm_branch_values ({max})",
            m.branches, m.values
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const OPEN: WasmLimits = WasmLimits {
        max_bytes: None,
        max_branches: None,
        max_branch_locals: None,
        max_branch_values: None,
    };

    fn measured(wat: &str) -> Measures {
        let wasm = wat::parse_str(wat).unwrap();
        let mut found = Vec::new();
        measure_functions(&wasm, &OPEN, &mut |_, m| found.push(m)).unwrap();
        found.pop().unwrap()
    }

    #[test]
    fn every_place_the_compiled_code_may_jump_is_a_branch() {
        let m = measured(
            r#"(module
              (type $t (func (param i32) (result i32 i64)))
              (tag $e (param i32 i32))
              (table 1 funcref)
              (func $f)
              (func (param i32) (local i64 f32)
                (block (loop (if (i32.const 0) (then (nop)) (else (nop)))))
                (block (br 0))
                (block (br_if 0 (i32.const 0)))
                (block (block (br_table 0 1 0 1 (i32.const 0))))
                (block (result funcref) (br_on_non_null 0 (ref.null func)) (drop) (ref.null func))
                (drop)
                (call_indirect (i32.const 0))
                (drop (table.get (i32.const 0)))
                (call $f)
                (block $out (result i32 i32)
                  (try_table (catch $e $out) (catch_all 1) (call $f) (call $f)) (unreachable))
                (drop) (drop)))"#,
        );
        // block loop if else, block br, block br_if, two blocks and two table targets, block
        // br_on_non_null, call_indirect, table.get, a block, a try_table and its two catches, and
        // the two calls inside it. The call outside a try_table is not a branch.
        assert_eq!(
            m,
            Measures {
                branches: 4 + 2 + 2 + 4 + 2 + 1 + 1 + 1 + 3 + 2,
                locals: 3,
                values: 1 + 2 + 2,
            }
        );
    }

    #[test]
    fn values_count_what_a_block_takes_and_gives_and_what_a_catch_receives() {
        let m = measured(
            r#"(module
              (type $two (func (param i32 i32) (result i32 i32 i32)))
              (tag $e (param i64 i64 i64))
              (func (local i32)
                (i32.const 0) (i32.const 0)
                (loop (type $two) (param i32 i32) (result i32 i32 i32) (i32.const 0))
                (drop) (drop) (drop)
                (block $b (result i64 i64 i64 exnref)
                  (try_table (catch_ref $e $b)) (unreachable))
                (drop) (drop) (drop) (drop)))"#,
        );
        assert_eq!((m.branches, m.values), (4, 5 + 4 + 4));
    }

    #[test]
    fn a_functions_parameters_are_among_its_locals() {
        let wasm = wat::parse_str(
            "(module (func (param i32 i32 i32) (local i64) (block)) (func (block) (block)))",
        )
        .unwrap();
        let limits = |max_branch_locals| WasmLimits {
            max_branch_locals: Some(max_branch_locals),
            ..WasmLimits::default()
        };
        assert!(check_wasm_limits(&wasm, &limits(4)).is_ok());
        let refused = check_wasm_limits(&wasm, &limits(3)).unwrap_err();
        assert!(refused.starts_with("function 0 "), "{refused}");
    }

    #[test]
    fn a_function_is_refused_at_the_first_count_over_a_limit() {
        let wasm = wat::parse_str("(module (func (block) (block) (block) (block)))").unwrap();
        let limits = WasmLimits {
            max_branches: Some(2),
            ..WasmLimits::default()
        };
        assert_eq!(
            check_wasm_limits(&wasm, &limits).unwrap_err(),
            "function 0 of the WebAssembly file holds at least 3 branches, over \
             max_wasm_branches (2)"
        );
    }

    #[test]
    fn a_file_the_read_cannot_parse_is_left_to_the_compiler() {
        let limits = WasmLimits {
            max_branches: Some(0),
            ..WasmLimits::default()
        };
        assert!(check_wasm_limits(b"not a module", &limits).is_ok());
        assert!(check_wasm_limits(b"\0asm\x01\0\0\0\x0a\xff", &limits).is_ok());
    }
}
