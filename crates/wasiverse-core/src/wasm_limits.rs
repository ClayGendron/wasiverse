#![forbid(unsafe_code)]
//! What a WebAssembly file of the caller's own may hold before it is compiled.
//!
//! Compiling runs before the program does, and nothing stops it: not the time limit, not the
//! memory limit, not a cancel. A file is trusted to compile. These bounds are what a cheap read of
//! the file can refuse before the compiler sees it: the file's size, and an estimate of what each
//! function costs to compile, computed from its shape. The estimate is a guard against shapes
//! known to make the compiler's work grow far faster than the function. It is not a bound on a
//! compile's time or memory, and its formula may change between releases.
//!
//! The estimate counts a function's branches, the places where its compiled code may split into
//! another block, and what the compiler must carry across them. Its terms are the branches
//! squared, the branches times the locals, the blocks that carry values times those values, the
//! values the branches carry, the locals written inside each block a branch joins, and the locals
//! written inside each `if` times the branches inside it. The eight bulk operations count as the
//! branches the engine adds around them to check fuel and the epoch. Each term is scaled so that
//! one unit is about one MiB of the compiler's memory, or about four milliseconds of its time,
//! whichever is more, for the costliest shapes measured. Real programs cost less than their
//! estimate.

use wasmparser::{BlockType, Catch, CompositeInnerType, Operator, Parser, Payload, TypeRef};
use wasmparser::{FunctionBody, WasmFeatures};

/// The largest WebAssembly file a call compiles by default: 128 MiB. The largest program
/// wasiverse ships, Python, is about 119 MB.
pub const DEFAULT_MAX_WASM_BYTES: usize = 128 * 1024 * 1024;

/// The highest estimated compile cost one function may have by default. The highest in the
/// programs wasiverse ships is 629, a function of Perl's; Python's is 496.
pub const DEFAULT_MAX_WASM_FUNCTION_COST: u64 = 1_000;

/// How many of each term make one unit of the estimate.
const PER_UNIT_BRANCHES_SQUARED: u128 = 500_000;
const PER_UNIT_BRANCH_LOCALS: u128 = 4_500;
const PER_UNIT_BLOCK_VALUES: u128 = 50_000;
const PER_UNIT_CARRIED: u128 = 10_000;
const PER_UNIT_JOINS: u128 = 500;
const PER_UNIT_IF_WRITES: u128 = 2_700;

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
    pub max_function_cost: Option<u64>,
}

impl Default for WasmLimits {
    fn default() -> Self {
        Self {
            max_bytes: Some(DEFAULT_MAX_WASM_BYTES),
            max_function_cost: Some(DEFAULT_MAX_WASM_FUNCTION_COST),
        }
    }
}

/// One function's shape, as the read found it.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Shape {
    pub(crate) branches: u64,
    /// Its locals, its parameters among them.
    pub(crate) locals: u64,
    /// The values its blocks take and give, its catches receive, and it returns.
    pub(crate) values: u64,
    /// Its blocks that take or give a value, and the function itself when it returns one.
    pub(crate) value_blocks: u64,
    /// The values its branches carry, each branch counted with the values its target takes.
    pub(crate) carried: u64,
    /// For each block a branch targets: the locals written inside it, which the compiler joins
    /// where it ends, or where it begins for a loop.
    pub(crate) joins: u64,
    /// For each `if`: the branches inside it times the locals written inside it, whose values
    /// from before the `if` the compiler keeps for its other arm.
    pub(crate) if_writes: u64,
}

impl Shape {
    fn terms(&self) -> [u128; 6] {
        let branches = u128::from(self.branches);
        [
            branches * branches / PER_UNIT_BRANCHES_SQUARED,
            branches * u128::from(self.locals) / PER_UNIT_BRANCH_LOCALS,
            u128::from(self.value_blocks) * u128::from(self.values) / PER_UNIT_BLOCK_VALUES,
            u128::from(self.carried) / PER_UNIT_CARRIED,
            u128::from(self.joins) / PER_UNIT_JOINS,
            u128::from(self.if_writes) / PER_UNIT_IF_WRITES,
        ]
    }

    /// The estimate of what this function costs to compile.
    pub(crate) fn cost(&self) -> u64 {
        u64::try_from(self.terms().iter().sum::<u128>()).unwrap_or(u64::MAX)
    }

    /// The largest term of the estimate, in a few words.
    fn largest(&self) -> String {
        let terms = self.terms();
        let largest = (0..terms.len()).max_by_key(|&i| terms[i]).unwrap_or(0);
        let (b, l) = (self.branches, self.locals);
        match largest {
            0 => format!("{b} branches"),
            1 => format!("{b} branches across {l} locals"),
            2 => format!(
                "{} blocks that carry {} values",
                self.value_blocks, self.values
            ),
            3 => format!("{} values carried by {b} branches", self.carried),
            4 => format!("{} locals joined where blocks end", self.joins),
            _ => format!(
                "locals written inside nested ifs, {} by the ifs' branches",
                self.if_writes
            ),
        }
    }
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
    if limits.max_function_cost.is_none() {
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
    /// The functions the file imports, which come before its own in the function index.
    imported: u64,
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
    each: &mut dyn FnMut(u64, Shape),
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
                    if let TypeRef::Func(_) = import.ty {
                        tables.imported += 1;
                    }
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
                let measured = measure(body as u64, &entry, own, &tables, limits)?;
                each(tables.imported + body as u64, measured);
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
    /// This is an `if`.
    is_if: bool,
    /// The values a branch to this block carries.
    arity: u64,
    /// The function's branches and local writes when this block opened.
    branches_before: u64,
    writes_before: u64,
    /// A branch targets this block.
    targeted: bool,
}

impl Frame {
    fn open(catches: bool, is_if: bool, arity: u64, m: &Shape, writes: u64) -> Self {
        Self {
            table: 0,
            catches,
            is_if,
            arity,
            branches_before: m.branches,
            writes_before: writes,
            targeted: false,
        }
    }
}

/// The values a block takes and gives.
fn block_type(tables: &Tables, ty: BlockType) -> (u64, u64) {
    match ty {
        BlockType::Empty => (0, 0),
        BlockType::Type(_) => (0, 1),
        BlockType::FuncType(index) => {
            let (params, results) = tables.func_type(index);
            (u64::from(params), u64::from(results))
        }
    }
}

/// Branches each bulk operation compiles to. With fuel or epochs on, the engine checks them
/// before and after an operation whose length is known only when it runs, and `table.copy`
/// adds blocks of its own.
fn bulk_branches(op: &Operator<'_>) -> u64 {
    match op {
        Operator::MemoryCopy { .. }
        | Operator::MemoryFill { .. }
        | Operator::MemoryInit { .. }
        | Operator::MemoryGrow { .. } => 2,
        Operator::TableFill { .. } | Operator::TableInit { .. } | Operator::TableGrow { .. } => 4,
        Operator::TableCopy { .. } => 6,
        _ => 0,
    }
}

fn measure(
    index: u64,
    entry: &FunctionBody<'_>,
    own: (u32, u32),
    tables: &Tables,
    limits: &WasmLimits,
) -> Result<Shape, String> {
    // The function's own results are carried to its end by every branch that leaves it.
    let mut m = Shape {
        locals: u64::from(own.0),
        values: u64::from(own.1),
        value_blocks: u64::from(own.1 > 0),
        ..Shape::default()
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
    let mut writes = 0u64;
    // The function's own body is the outermost block a branch may target.
    let mut frames = vec![Frame::open(false, false, u64::from(own.1), &m, writes)];
    let mut catching = 0u64;
    let mut tables_seen = 0u64;
    while !ops.eof() {
        let Ok(op) = ops.read() else { break };
        let before = m;
        let mut carried = 0u64;
        let branches = match op {
            Operator::LocalSet { .. } | Operator::LocalTee { .. } => {
                writes += 1;
                0
            }
            Operator::Block { blockty }
            | Operator::Loop { blockty }
            | Operator::If { blockty }
            | Operator::Try { blockty } => {
                let (params, results) = block_type(tables, blockty);
                let is_loop = matches!(op, Operator::Loop { .. });
                let arity = if is_loop { params } else { results };
                let is_if = matches!(op, Operator::If { .. });
                m.values = m.values.saturating_add(params + results);
                m.value_blocks += u64::from(params + results > 0);
                frames.push(Frame::open(false, is_if, arity, &m, writes));
                1
            }
            Operator::TryTable { try_table } => {
                let (params, results) = block_type(tables, try_table.ty);
                let mut received = 0;
                for catch in &try_table.catches {
                    let (depth, payload) = match *catch {
                        Catch::One { tag, label } => (label, tables.tag_params(tag)),
                        Catch::OneRef { tag, label } => (label, tables.tag_params(tag) + 1),
                        Catch::All { label } => (label, 0),
                        Catch::AllRef { label } => (label, 1),
                    };
                    received += payload;
                    carried += target(&mut frames, depth);
                }
                m.values = m.values.saturating_add(params + results + received);
                m.value_blocks += u64::from(params + results + received > 0);
                let catches = !try_table.catches.is_empty();
                catching += u64::from(catches);
                frames.push(Frame::open(catches, false, results, &m, writes));
                1 + try_table.catches.len() as u64
            }
            Operator::End | Operator::Delegate { .. } => {
                if let Some(frame) = frames.pop() {
                    catching -= u64::from(frame.catches);
                    let written = writes.saturating_sub(frame.writes_before).min(m.locals);
                    if frame.targeted {
                        m.joins = m.joins.saturating_add(written);
                    }
                    if frame.is_if {
                        let inside = m.branches.saturating_sub(frame.branches_before);
                        m.if_writes = m.if_writes.saturating_add(inside.saturating_mul(written));
                    }
                }
                0
            }
            Operator::Br { relative_depth }
            | Operator::BrIf { relative_depth }
            | Operator::BrOnNull { relative_depth }
            | Operator::BrOnNonNull { relative_depth }
            | Operator::BrOnCast { relative_depth, .. }
            | Operator::BrOnCastFail { relative_depth, .. } => {
                carried += target(&mut frames, relative_depth);
                1
            }
            Operator::Else => {
                // The arm that ends here carries the `if`'s results to its end.
                if let Some(frame) = frames.last_mut() {
                    frame.targeted = true;
                    carried += frame.arity;
                }
                1
            }
            Operator::Catch { .. }
            | Operator::CatchAll
            | Operator::TableGet { .. }
            | Operator::ReturnCallIndirect { .. } => 1,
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
                            carried += target(&mut frames, depth);
                            distinct += 1;
                        }
                        Some(_) => {}
                        None => distinct += 1,
                    }
                }
                distinct
            }
            Operator::CallIndirect { .. } => 1 + u64::from(catching > 0),
            Operator::Call { .. }
            | Operator::CallRef { .. }
            | Operator::Throw { .. }
            | Operator::ThrowRef => u64::from(catching > 0),
            ref other => bulk_branches(other),
        };
        m.branches = m.branches.saturating_add(branches);
        m.carried = m.carried.saturating_add(carried);
        if m != before {
            over(tables.imported + index, &m, limits)?;
        }
    }
    Ok(m)
}

/// Mark the block `depth` levels out as a branch's target, and give the values the branch
/// carries to it.
fn target(frames: &mut [Frame], depth: u32) -> u64 {
    match frames.len().checked_sub(1 + depth as usize) {
        Some(i) => {
            frames[i].targeted = true;
            frames[i].arity
        }
        None => 0,
    }
}

fn over(index: u64, m: &Shape, limits: &WasmLimits) -> Result<(), String> {
    let Some(max) = limits.max_function_cost else {
        return Ok(());
    };
    let cost = m.cost();
    if cost <= max {
        return Ok(());
    }
    Err(format!(
        "function {index} of the WebAssembly file has an estimated compile cost of at least \
         {cost}, over max_wasm_function_cost ({max}), mostly from {}",
        m.largest()
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    const OPEN: WasmLimits = WasmLimits {
        max_bytes: None,
        max_function_cost: None,
    };

    fn measured(wat: &str) -> Shape {
        let wasm = wat::parse_str(wat).unwrap();
        let mut found = Vec::new();
        measure_functions(&wasm, &OPEN, &mut |_, m| found.push(m)).unwrap();
        found.pop().unwrap()
    }

    fn refused(wat: &str, max: u64) -> String {
        let limits = WasmLimits {
            max_function_cost: Some(max),
            ..WasmLimits::default()
        };
        check_wasm_limits(&wat::parse_str(wat).unwrap(), &limits).unwrap_err()
    }

    #[test]
    fn every_place_the_compiled_code_may_jump_is_a_branch() {
        let m = measured(
            r#"(module
              (type $t (func (param i32) (result i32 i64)))
              (tag $e (param i32 i32))
              (table 1 funcref)
              (memory 1)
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
                (drop) (drop)
                (memory.copy (i32.const 0) (i32.const 0) (local.get 0))
                (memory.fill (i32.const 0) (i32.const 0) (local.get 0))
                (drop (memory.grow (local.get 0)))
                (table.copy (i32.const 0) (i32.const 0) (local.get 0))
                (drop (table.grow (ref.null func) (local.get 0)))
                (table.fill (i32.const 0) (ref.null func) (local.get 0))))"#,
        );
        // block loop if else, block br, block br_if, two blocks and two table targets, block
        // br_on_non_null, call_indirect, table.get, a block, a try_table and its two catches,
        // the two calls inside it, then two for each memory operation, six for table.copy, and
        // four for each other table operation. The call outside a try_table is not a branch.
        assert_eq!(
            m.branches,
            4 + 2 + 2 + 4 + 2 + 1 + 1 + 1 + 3 + 2 + 3 * 2 + 6 + 2 * 4
        );
        assert_eq!(m.locals, 3);
    }

    #[test]
    fn values_count_what_blocks_take_give_and_return_and_what_branches_carry() {
        let m = measured(
            r#"(module
              (type $two (func (param i32 i32) (result i32 i32 i32)))
              (tag $e (param i64 i64 i64))
              (func (result i32 i32) (local i32)
                (i32.const 0) (i32.const 0)
                (loop $l (type $two) (param i32 i32) (result i32 i32 i32)
                  (br_if $l (local.get 0)) (i32.const 0))
                (drop) (drop) (drop)
                (block $b (result i64 i64 i64 exnref)
                  (try_table (catch_ref $e $b)) (unreachable))
                (drop) (drop) (drop) (drop)
                (br_if 0 (i32.const 0) (i32.const 0) (local.get 0))
                (i32.const 0) (i32.const 0)))"#,
        );
        // Values: the function's own two results, the loop's five, the block's four, and the
        // catch's four. The loop, the block, the try_table, and the function carry values.
        assert_eq!((m.values, m.value_blocks), (2 + 5 + 4 + 4, 4));
        // Carried: the br_if to the loop takes its two parameters, the catch gives the block
        // its four values, and the br_if to the function's end carries its two results.
        assert_eq!(m.carried, 2 + 4 + 2);
    }

    #[test]
    fn locals_written_inside_a_block_count_where_a_branch_joins_it() {
        let joined = measured(
            r#"(module (func (param i32) (local i32 i32)
              (loop $l
                (local.set 1 (local.get 0)) (local.set 2 (local.get 0)) (local.set 1 (local.get 0))
                (br_if $l (local.get 0)))
              (block (local.set 1 (local.get 0)))))"#,
        );
        // The loop is joined by a branch and holds three writes, two locals' worth after the
        // cap at the function's three locals; the block holds a write but no branch joins it.
        assert_eq!(joined.joins, 3);
        let nested = measured(
            r#"(module (func (param i32) (local i32)
              (if (local.get 0)
                (then (local.set 1 (local.get 0))
                  (if (local.get 0) (then (local.set 1 (local.get 0)))))
                (else (local.set 1 (local.get 0))))))"#,
        );
        // The outer if holds three branches, itself, the inner if, and its else, and three
        // writes, two locals' worth after the cap at the function's two locals. The inner if
        // holds its own branch and one write.
        assert_eq!(nested.if_writes, 3 * 2 + 1);
    }

    #[test]
    fn a_functions_parameters_are_among_its_locals() {
        let m = measured("(module (func (param i32 i32 i32) (local i64) (block)))");
        assert_eq!((m.branches, m.locals), (1, 4));
    }

    #[test]
    fn a_function_is_refused_at_the_first_estimate_over_the_limit() {
        // Empty blocks add only to the branches squared: 999 of them estimate 1, and the
        // thousandth makes 2. The read stops there, before the blocks after it.
        let blocks = "(block)".repeat(5_000);
        assert_eq!(
            refused(&format!("(module (func {blocks}))"), 1),
            "function 0 of the WebAssembly file has an estimated compile cost of at least 2, \
             over max_wasm_function_cost (1), mostly from 1000 branches"
        );
    }

    #[test]
    fn the_refusal_names_a_function_by_its_index_in_the_file() {
        let blocks = "(block)".repeat(1_000);
        let refused = refused(
            &format!(
                r#"(module
                  (import "a" "b" (func))
                  (import "a" "c" (func))
                  (func)
                  (func {blocks}))"#
            ),
            1,
        );
        assert!(
            refused.starts_with("function 3 of the WebAssembly file "),
            "{refused}"
        );
    }

    #[test]
    fn a_file_the_read_cannot_parse_is_left_to_the_compiler() {
        let limits = WasmLimits {
            max_function_cost: Some(1),
            ..WasmLimits::default()
        };
        assert!(check_wasm_limits(b"not a module", &limits).is_ok());
        assert!(check_wasm_limits(b"\0asm\x01\0\0\0\x0a\xff", &limits).is_ok());
    }
}
