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
//! another block, and what the compiler must carry across them. Each branch counts the branches
//! it must come after on every path from the function's start, so a long run of branches one
//! after another costs the square of its length, and a dispatch to many short cases does not.
//! The branches squared count too, far more lightly. Then come the branches times the locals,
//! the blocks that carry values times those values, those values times the branches before their
//! block ends, the values given by ifs nested in one another, the values the branches carry, the
//! locals written inside each block a branch joins, the locals written inside each `if` with an
//! `else` times the ifs nested inside it, the values each call passes and returns, and the
//! `try_table` blocks and catch clauses squared. The eight bulk operations count as the branches
//! the engine adds around them to check fuel and the epoch. The weights were set from the shapes
//! measured to grow fastest, then lightened until every large real program measured estimates
//! under a third of the default.

use wasmtime::wasmparser::{
    BlockType, Catch, CompositeInnerType, Operator, Parser, Payload, TypeRef,
};
use wasmtime::wasmparser::{FunctionBody, WasmFeatures};

/// The largest WebAssembly file a call compiles by default: 128 MiB. The largest program
/// wasiverse ships, Python, is about 119 MB.
pub const DEFAULT_MAX_WASM_BYTES: usize = 128 * 1024 * 1024;

/// The highest estimated compile cost one function may have by default. Every function of the
/// programs wasiverse ships, and of the large real programs measured, estimates under a third
/// of it.
pub const DEFAULT_MAX_WASM_FUNCTION_COST: u64 = 1_000;

/// How many of each term make one unit of the estimate.
const PER_UNIT_DEPTH: u128 = 250_000;
const PER_UNIT_BRANCHES_SQUARED: u128 = 45_000_000;
const PER_UNIT_BRANCH_LOCALS: u128 = 4_500;
const PER_UNIT_BLOCK_VALUES: u128 = 50_000;
const PER_UNIT_ONE_VALUE_BLOCKS: u128 = 1_200_000;
const PER_UNIT_NESTED_VALUES: u128 = 30_000;
const PER_UNIT_VALUE_SPAN: u128 = 25_000;
const PER_UNIT_CARRIED: u128 = 10_000;
const PER_UNIT_JOINS: u128 = 500;
const PER_UNIT_IF_WRITES: u128 = 1_400;
const PER_UNIT_CALL_VALUES: u128 = 600;
const PER_UNIT_HANDLERS_SQUARED: u128 = 1_000_000;

/// For each value a block carries, the compiler keeps a table of 4 bytes for every block compiled
/// before that value is last set. A function may have this many entries at no cost, since a
/// generated lexer of the largest size found, with thousands of choices of one value, has nearly
/// as many and takes 1.7 GiB. The same entries in a plain run of choices take twice that. Past
/// them each entry counts, so what is accepted stays near that size.
const FREE_VALUE_SPAN: u64 = 400_000_000;

/// The blocks the compiler makes of one loop. The engine checks the fuel and the time limit where
/// a loop starts, and each check is blocks of its own beside the loop's two.
const BLOCKS_OF_A_LOOP: u64 = 7;

/// The tables of a block of several values count this many times over. No real function was found
/// to need the room above for them, so the room they get is about a sixth of it.
const SEVERAL_VALUES: u64 = 6;

/// A call or a throw costs the compiler about as much as four values passed, before any value
/// it passes.
const CALL_ITSELF: u64 = 4;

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
    pub(crate) loops: u64,
    /// For each branch, how many branches come before it on every path from the function's
    /// start: the depth of its block in the tree of blocks that must run before others.
    pub(crate) depth: u64,
    /// Its locals, its parameters among them.
    pub(crate) locals: u64,
    /// The values its blocks take and give, its catches receive, and it returns.
    pub(crate) values: u64,
    /// Its blocks that take or give a value, and the function itself when it returns one.
    pub(crate) value_blocks: u64,
    /// Those of them that take or give one value alone, as a choice between two values does.
    pub(crate) one_value_blocks: u64,
    /// For each block that takes or gives values: those values times the branches read before the
    /// block ended, each loop among them counted as [`BLOCKS_OF_A_LOOP`], and all of it counted
    /// [`SEVERAL_VALUES`] times over for a block of more than one value.
    pub(crate) value_span: u64,
    /// For each `if` with an `else`: the values it takes and gives times the ifs nested inside it,
    /// one inside the other. The compiler gathers such values into one list, and copies the list
    /// for each `if` it adds.
    pub(crate) nested_values: u64,
    /// The values its branches carry, each branch counted with the values its target takes, and
    /// each entry of a `br_table` that returns from the function with the function's results.
    pub(crate) carried: u64,
    /// For each block a branch targets, and each `if`: the locals written inside it, which the
    /// compiler joins where it ends, or where it begins for a loop.
    pub(crate) joins: u64,
    /// For each `if` with an `else`: the locals written inside it times the ifs nested inside
    /// it, one inside the other. The compiler keeps each one's value from before every such
    /// `if` for its `else`.
    pub(crate) if_writes: u64,
    /// The values each call passes and returns, and each throw passes, with each call and throw
    /// counted as a few values of its own.
    pub(crate) call_values: u64,
    /// Its `try_table`s, and their catch clauses.
    pub(crate) try_tables: u64,
    pub(crate) catches: u64,
}

impl Shape {
    pub(crate) fn terms(&self) -> [u128; 9] {
        let branches = u128::from(self.branches);
        [
            u128::from(self.depth) / PER_UNIT_DEPTH,
            branches * branches / PER_UNIT_BRANCHES_SQUARED,
            branches * u128::from(self.locals) / PER_UNIT_BRANCH_LOCALS,
            self.block_values(),
            u128::from(self.carried) / PER_UNIT_CARRIED,
            u128::from(self.joins) / PER_UNIT_JOINS,
            u128::from(self.if_writes) / PER_UNIT_IF_WRITES,
            u128::from(self.call_values) / PER_UNIT_CALL_VALUES,
            self.handlers() * self.handlers() / PER_UNIT_HANDLERS_SQUARED,
        ]
    }

    /// The blocks that carry values times those values, the values of nested ifs, and the tables
    /// kept for all of them. Blocks of one value each, as a generated parser holds thousands of,
    /// cost less among themselves than blocks of many values.
    fn block_values(&self) -> u128 {
        let all = u128::from(self.value_blocks) * u128::from(self.values);
        let ones = u128::from(self.one_value_blocks) * u128::from(self.one_value_blocks);
        let span = u128::from(self.value_span.saturating_sub(FREE_VALUE_SPAN));
        (all - ones.min(all)) / PER_UNIT_BLOCK_VALUES
            + ones / PER_UNIT_ONE_VALUE_BLOCKS
            + u128::from(self.nested_values) / PER_UNIT_NESTED_VALUES
            + span / PER_UNIT_VALUE_SPAN
    }

    /// The places that handle a throw: each `try_table` counts as two, each catch clause as one.
    /// The compiler's work grows with their square even when they sit side by side.
    fn handlers(&self) -> u128 {
        2 * u128::from(self.try_tables) + u128::from(self.catches)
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
            0 => format!("{b} branches that follow one another"),
            1 => format!("{b} branches"),
            2 => format!("{b} branches across {l} locals"),
            3 => format!(
                "{} blocks that carry {} values",
                self.value_blocks, self.values
            ),
            4 => format!("{} values carried by {b} branches", self.carried),
            5 => format!("{} locals joined where blocks end", self.joins),
            6 => format!(
                "locals written inside nested ifs with an else, {} by the ifs inside them",
                self.if_writes
            ),
            7 => format!(
                "{} values passed to and returned by calls",
                self.call_values
            ),
            _ => format!(
                "{} try_table blocks and {} catch clauses",
                self.try_tables, self.catches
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
/// type of each function, imported or defined, and each tag's parameter count.
#[derive(Default)]
struct Tables {
    types: Vec<(u32, u32)>,
    /// The type of each function in the function index: the imported ones, then the file's own.
    functions: Vec<u32>,
    tags: Vec<u32>,
    /// The functions the file imports, which come before its own in the function index.
    imported: u64,
}

impl Tables {
    fn func_type(&self, index: u32) -> (u32, u32) {
        self.types.get(index as usize).copied().unwrap_or((0, 0))
    }

    /// The values a call of the function `index` passes and returns.
    fn call_values(&self, index: u32) -> u64 {
        let (params, results) = self
            .functions
            .get(index as usize)
            .map_or((0, 0), |t| self.func_type(*t));
        u64::from(params) + u64::from(results)
    }

    /// The values a call through the function type `index` passes and returns.
    fn type_values(&self, index: u32) -> u64 {
        let (params, results) = self.func_type(index);
        u64::from(params) + u64::from(results)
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
    let mut body = 0u64;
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
                    if let TypeRef::Func(ty) = import.ty {
                        if tables.functions.len() >= MAX_FUNCTIONS {
                            return Ok(());
                        }
                        tables.functions.push(ty);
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
                    if tables.functions.len() >= MAX_FUNCTIONS {
                        return Ok(());
                    }
                    tables.functions.push(ty);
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
                let index = tables.imported + body;
                let own = usize::try_from(index)
                    .ok()
                    .and_then(|i| tables.functions.get(i))
                    .map_or((0, 0), |t| tables.func_type(*t));
                let measured = measure(index, &entry, own, &tables, limits)?;
                each(index, measured);
                body += 1;
            }
            _ => {}
        }
    }
    Ok(())
}

/// No branch yet reaches a block's end.
const NONE: u64 = u64::MAX;

/// One open block of a function body, as the read keeps it.
///
/// A file may nest as many blocks as the limit lets through, so a frame is kept small.
struct Frame {
    /// The last `br_table` that counted this block as its target, so a table counts each
    /// target once.
    table: u32,
    /// A `try_table` that catches is `Catching`: a call or a throw inside it may jump.
    kind: Kind,
    /// This is an `if` that has reached its `else`.
    has_else: bool,
    /// The values a branch to this block carries.
    arity: u32,
    /// The values this block takes and gives, and its catches receive.
    values: u32,
    /// The function's local writes when this block opened. A body is under 4 GiB.
    writes_before: u32,
    /// A branch targets this block.
    targeted: bool,
    /// The depth of the code where this block opened, and the least depth of any code that
    /// reaches its end: the block that follows the end is one below the shallowest of them.
    depth: u64,
    reach: u64,
    /// For an `if` past its `else`: the least depth that reached its end from its first arm.
    first_arm: u64,
    /// The most ifs nested one inside another inside this block.
    nested_ifs: u32,
}

impl Frame {
    fn open(kind: Kind, arity: u64, values: u64, writes: u32, depth: u64) -> Self {
        Self {
            table: 0,
            kind,
            has_else: false,
            arity: u32::try_from(arity).unwrap_or(u32::MAX),
            values: u32::try_from(values).unwrap_or(u32::MAX),
            writes_before: writes,
            targeted: false,
            depth,
            reach: NONE,
            first_arm: NONE,
            nested_ifs: 0,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    Block,
    Loop,
    If,
    Catching,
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

/// Where the read is in a function body: how deep its code is, and whether any path reaches it.
struct Place {
    depth: u64,
    live: bool,
}

impl Place {
    /// `count` branches that each may go on to the code after them, which is then one deeper.
    fn fall_through(&mut self, m: &mut Shape, count: u64) {
        for _ in 0..count {
            m.depth = m.depth.saturating_add(self.depth);
            self.depth = self.depth.saturating_add(1);
        }
    }

    /// A branch that never goes on to the code after it, which no path reaches until the
    /// block ends.
    fn leave(&mut self, m: &mut Shape) {
        m.depth = m.depth.saturating_add(self.depth);
        self.live = false;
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
        one_value_blocks: u64::from(own.1 == 1),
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
    let mut writes = 0u32;
    let mut at = Place {
        depth: 0,
        live: true,
    };
    // The function's own body is the outermost block a branch may target.
    let results = u64::from(own.1);
    let mut frames = vec![Frame::open(Kind::Block, results, results, writes, 0)];
    let mut catching = 0u64;
    let mut tables_seen = 0u32;
    while !ops.eof() {
        let Ok(op) = ops.read() else { break };
        let before = m;
        let mut carried = 0u64;
        let branches = match op {
            Operator::LocalSet { .. } | Operator::LocalTee { .. } => {
                writes = writes.saturating_add(1);
                0
            }
            Operator::Block { blockty }
            | Operator::Loop { blockty }
            | Operator::If { blockty }
            | Operator::Try { blockty } => {
                let (params, results) = block_type(tables, blockty);
                let kind = match op {
                    Operator::Loop { .. } => Kind::Loop,
                    Operator::If { .. } => Kind::If,
                    _ => Kind::Block,
                };
                let arity = if matches!(kind, Kind::Loop) {
                    params
                } else {
                    results
                };
                let values = params + results;
                m.values = m.values.saturating_add(values);
                m.value_blocks += u64::from(values > 0);
                m.one_value_blocks += u64::from(values == 1);
                m.loops += u64::from(matches!(kind, Kind::Loop));
                frames.push(Frame::open(kind, arity, values, writes, at.depth));
                // A loop's start and an `if`'s arm are blocks of their own below the code
                // before them.
                if !matches!(kind, Kind::Block) {
                    at.fall_through(&mut m, 1);
                }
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
                    carried += target(&mut frames, depth, at.depth);
                }
                let values = params + results + received;
                m.values = m.values.saturating_add(values);
                m.value_blocks += u64::from(values > 0);
                m.one_value_blocks += u64::from(values == 1);
                m.try_tables += 1;
                m.catches = m.catches.saturating_add(try_table.catches.len() as u64);
                let catches = !try_table.catches.is_empty();
                catching += u64::from(catches);
                let kind = if catches { Kind::Catching } else { Kind::Block };
                frames.push(Frame::open(kind, results, values, writes, at.depth));
                1 + try_table.catches.len() as u64
            }
            Operator::End | Operator::Delegate { .. } => {
                if let Some(frame) = frames.pop() {
                    end(&mut m, &mut at, &frame, writes);
                    catching -= u64::from(frame.kind == Kind::Catching);
                    let nested = frame
                        .nested_ifs
                        .saturating_add(u32::from(frame.kind == Kind::If));
                    if let Some(outer) = frames.last_mut() {
                        outer.nested_ifs = outer.nested_ifs.max(nested);
                    }
                }
                0
            }
            Operator::Br { relative_depth } => {
                carried += target(&mut frames, relative_depth, at.depth);
                at.leave(&mut m);
                1
            }
            Operator::BrIf { relative_depth }
            | Operator::BrOnNull { relative_depth }
            | Operator::BrOnNonNull { relative_depth }
            | Operator::BrOnCast { relative_depth, .. }
            | Operator::BrOnCastFail { relative_depth, .. } => {
                carried += target(&mut frames, relative_depth, at.depth);
                at.fall_through(&mut m, 1);
                1
            }
            Operator::Else => {
                // The arm that ends here carries the `if`'s results to its end. The other arm
                // starts one below the `if`.
                if let Some(frame) = frames.last_mut() {
                    frame.targeted = true;
                    frame.has_else = true;
                    carried += u64::from(frame.arity);
                    if at.live {
                        frame.reach = frame.reach.min(at.depth);
                    }
                    frame.first_arm = frame.reach;
                    frame.reach = NONE;
                    at = Place {
                        depth: frame.depth.saturating_add(1),
                        live: true,
                    };
                }
                1
            }
            Operator::Catch { .. } | Operator::CatchAll => 1,
            Operator::TableGet { .. } => {
                at.fall_through(&mut m, 1);
                1
            }
            Operator::BrTable { targets } => {
                tables_seen = tables_seen.wrapping_add(1);
                let mut distinct = 0u64;
                let depths = targets
                    .targets()
                    .chain(std::iter::once(Ok(targets.default())));
                for depth in depths {
                    let Ok(depth) = depth else { break };
                    match frames.len().checked_sub(1 + depth as usize) {
                        // An entry that returns from the function carries its results each
                        // time: the engine moves them out once for every entry.
                        Some(0) => {
                            carried += target(&mut frames, depth, at.depth);
                            distinct += u64::from(frames[0].table != tables_seen);
                            frames[0].table = tables_seen;
                        }
                        Some(i) if frames[i].table != tables_seen => {
                            frames[i].table = tables_seen;
                            carried += target(&mut frames, depth, at.depth);
                            distinct += 1;
                        }
                        Some(_) => {}
                        None => distinct += 1,
                    }
                }
                at.leave(&mut m);
                distinct
            }
            Operator::Call { function_index } | Operator::ReturnCall { function_index } => {
                m.call_values = m
                    .call_values
                    .saturating_add(tables.call_values(function_index));
                call(&mut m, &mut at, &op, catching)
            }
            Operator::CallIndirect { type_index, .. }
            | Operator::ReturnCallIndirect { type_index, .. }
            | Operator::CallRef { type_index }
            | Operator::ReturnCallRef { type_index } => {
                m.call_values = m.call_values.saturating_add(tables.type_values(type_index));
                call(&mut m, &mut at, &op, catching)
            }
            Operator::Throw { tag_index } => {
                let values = CALL_ITSELF + tables.tag_params(tag_index);
                m.call_values = m.call_values.saturating_add(values);
                at.leave(&mut m);
                u64::from(catching > 0)
            }
            Operator::ThrowRef | Operator::Return | Operator::Unreachable => {
                if matches!(op, Operator::ThrowRef) {
                    m.call_values = m.call_values.saturating_add(CALL_ITSELF);
                }
                at.live = false;
                u64::from(catching > 0 && matches!(op, Operator::ThrowRef))
            }
            ref other => {
                let bulk = bulk_branches(other);
                at.fall_through(&mut m, bulk);
                bulk
            }
        };
        m.branches = m.branches.saturating_add(branches);
        m.carried = m.carried.saturating_add(carried);
        if m != before {
            over(index, &m, limits)?;
        }
    }
    Ok(m)
}

/// A call's branches: `call_indirect` checks its table entry, and a call inside a catching
/// `try_table` may jump to the catch. A call that returns from the function goes on to no code.
fn call(m: &mut Shape, at: &mut Place, op: &Operator<'_>, catching: u64) -> u64 {
    m.call_values = m.call_values.saturating_add(CALL_ITSELF);
    let checks = u64::from(matches!(
        op,
        Operator::CallIndirect { .. } | Operator::ReturnCallIndirect { .. }
    ));
    let may_jump = u64::from(catching > 0);
    if matches!(
        op,
        Operator::ReturnCall { .. }
            | Operator::ReturnCallIndirect { .. }
            | Operator::ReturnCallRef { .. }
    ) {
        at.fall_through(m, checks);
        at.leave(m);
        checks + may_jump
    } else {
        at.fall_through(m, checks + may_jump);
        checks + may_jump
    }
}

/// Close `frame` at its `end`: count the values it carried, the locals joined there and the ifs
/// nested inside, and move the read to the block that follows.
fn end(m: &mut Shape, at: &mut Place, frame: &Frame, writes: u32) {
    let written = u64::from(writes.saturating_sub(frame.writes_before)).min(m.locals);
    let is_if = frame.kind == Kind::If;
    let values = u64::from(frame.values);
    let tables = if values > 1 {
        values.saturating_mul(SEVERAL_VALUES)
    } else {
        values
    };
    let blocks = m
        .branches
        .saturating_add(m.loops.saturating_mul(BLOCKS_OF_A_LOOP - 1));
    m.value_span = m.value_span.saturating_add(tables.saturating_mul(blocks));
    // An `if` joins its arms, or its one arm and the path that skips it, where it ends.
    if frame.targeted || is_if {
        m.joins = m.joins.saturating_add(written);
    }
    if is_if && frame.has_else {
        let nested = u64::from(frame.nested_ifs);
        m.if_writes = m.if_writes.saturating_add(written.saturating_mul(nested));
        m.nested_values = m
            .nested_values
            .saturating_add(values.saturating_mul(nested));
    }
    // A loop's end, and the end of a block no branch reaches, go on in the block before them.
    if frame.kind == Kind::Loop || !(frame.targeted || is_if) {
        return;
    }
    let mut reach = frame.reach;
    if at.live {
        reach = reach.min(at.depth);
    }
    // Both arms of an `if` start at the `if`, so when each reaches the end, the end is one below
    // the `if`. When one alone does, it is one below that arm's code.
    if is_if && (!frame.has_else || (frame.first_arm != NONE && reach != NONE)) {
        reach = reach.min(frame.depth);
    }
    reach = reach.min(frame.first_arm);
    *at = if reach == NONE {
        Place {
            depth: frame.depth,
            live: false,
        }
    } else {
        Place {
            depth: reach.saturating_add(1),
            live: true,
        }
    };
}

/// Mark the block `depth` levels out as a branch's target, from code at `from`, and give the
/// values the branch carries to it.
fn target(frames: &mut [Frame], depth: u32, from: u64) -> u64 {
    match frames.len().checked_sub(1 + depth as usize) {
        Some(i) => {
            frames[i].targeted = true;
            frames[i].reach = frames[i].reach.min(from);
            u64::from(frames[i].arity)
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
        // Each if joins what is written inside it where it ends, an if with no else too: the
        // outer if's three writes, two locals' worth after the cap, and the inner if's one.
        assert_eq!(nested.joins, 2 + 1);
        // The outer if has an else, and one if nested inside it, so its two locals count once.
        // The inner if has no else, so nothing is kept for one.
        assert_eq!(nested.if_writes, 2);
    }

    #[test]
    fn locals_written_inside_nested_ifs_count_by_how_deep_the_ifs_nest() {
        let nest = |depth: usize, ifs_inside_each_arm: usize| {
            let arm =
                "(if (local.get 0) (then (local.set 1 (local.get 0))))".repeat(ifs_inside_each_arm);
            let open = "(if (local.get 0) (then (local.set 1 (local.get 0)) ".repeat(depth);
            let close = ") (else (local.set 1 (local.get 0))))".repeat(depth);
            measured(&format!(
                "(module (func (param i32) (local i32) {open}{arm}{close}))"
            ))
        };
        // Ten ifs with an else, nested: the outermost has nine nested inside it, the next eight,
        // and so on. Each holds at least two writes, the function's two locals' worth.
        assert_eq!(nest(10, 0).if_writes, 2 * (0..10).sum::<u64>());
        // Side by side inside the innermost, ifs add one level, however many there are.
        assert_eq!(nest(10, 50).if_writes, 2 * (1..11).sum::<u64>());
    }

    #[test]
    fn a_branch_counts_the_branches_before_it_on_every_path() {
        // Three br_if in a row: each is one below the last.
        let run = measured(
            "(module (func (param i32) (block (br_if 0 (local.get 0)) (br_if 0 (local.get 0)) \
             (br_if 0 (local.get 0)))))",
        );
        assert_eq!(run.depth, 1 + 2);
        // A br_table to three short cases: each case is reached from the table alone, so the
        // two branches in each are one and two below the table, whatever the order of the cases.
        let cases = measured(
            "(module (func (param i32) (block $out (block (block (block \
               (br_table 0 1 2 (local.get 0))) \
             (br_if $out (local.get 0)) (br $out)) \
             (br_if $out (local.get 0)) (br $out)) \
             (br_if $out (local.get 0)) (br $out))))",
        );
        assert_eq!(cases.depth, 3 * (1 + 2));
        // Both arms of an if start at the if, so the code after it is one below the if, and an
        // if after it is one below that.
        let arms = measured(
            "(module (func (param i32) \
             (if (local.get 0) (then (br_if 0 (local.get 0))) (else (br_if 0 (local.get 0)))) \
             (if (local.get 0) (then))))",
        );
        assert_eq!(arms.depth, 1 + 1 + 1);
        // An end that one path alone reaches is one below that path.
        let one_way = measured(
            "(module (func (param i32) (block (br_if 1 (local.get 0)) (br_if 1 (local.get 0)) \
             (br 0)) (br_if 0 (local.get 0))))",
        );
        assert_eq!(one_way.depth, 1 + 2 + 3);
    }

    #[test]
    fn a_long_run_of_branches_costs_more_than_a_dispatch_to_as_many_short_cases() {
        let n = 20_000;
        let run = measured(&format!(
            "(module (func (param i32) (block {})))",
            "(br_if 0 (local.get 0))".repeat(n)
        ));
        // A block around n blocks, a br_table to each, and after each block's end a case of one
        // br_if out.
        let mut cases = "block ".repeat(n + 1) + "local.get 0 br_table";
        for i in 0..=n {
            cases.push_str(&format!(" {i}"));
        }
        for i in 0..n {
            cases.push_str(&format!(" end local.get 0 br_if {}", n - i - 1));
        }
        let dispatch = measured(&format!("(module (func (param i32) {cases} end))"));
        assert_eq!(run.depth, (n as u64) * (n as u64 - 1) / 2);
        assert!(run.cost() >= 700, "{run:?}");
        assert!(dispatch.cost() < run.cost() / 4, "{dispatch:?}");
    }

    #[test]
    fn each_call_counts_the_values_it_passes_and_returns() {
        let m = measured(
            r#"(module
              (type $t (func (param i32 i32 i32) (result i64 i64)))
              (import "a" "b" (func $imported (param i32) (result i32)))
              (tag $e (param i32 i32 i32 i32))
              (table 1 funcref)
              (func $f (type $t) (i64.const 0) (i64.const 0))
              (elem declare func $f)
              (func (param i32) (result i64 i64)
                (drop (call $imported (i32.const 0)))
                (drop (drop (call $f (i32.const 0) (i32.const 0) (i32.const 0))))
                (drop (drop (call_indirect (type $t) (i32.const 0) (i32.const 0) (i32.const 0)
                  (i32.const 0))))
                (drop (drop (call_ref $t (i32.const 0) (i32.const 0) (i32.const 0) (ref.func $f))))
                (if (local.get 0) (then
                  (throw $e (i32.const 0) (i32.const 0) (i32.const 0) (i32.const 0))))
                (return_call $f (i32.const 0) (i32.const 0) (i32.const 0))))"#,
        );
        // The imported function's one and one, four calls of the type's three and two, and the
        // throw's four, and four for each of the five calls and the throw.
        assert_eq!(m.call_values, 2 + 4 * 5 + 4 + 6 * CALL_ITSELF);
    }

    /// The limit lets through a function of about 212,000 nested blocks, and the read keeps a
    /// frame for each open one, so the frames stay under 16 MiB.
    #[test]
    fn a_frame_of_the_read_is_small() {
        assert!(std::mem::size_of::<Frame>() <= 48);
    }

    #[test]
    fn try_tables_and_their_catch_clauses_count_by_their_square() {
        let m = measured(
            r#"(module (tag $e) (func
              (block (try_table (catch $e 0) (catch_all 0)))
              (try_table)
              (block (try_table (catch_all 0)))))"#,
        );
        assert_eq!((m.try_tables, m.catches), (3, 3));
        // Each try_table counts as two, each clause as one.
        assert_eq!(m.terms()[8], 0);
        let side_by_side =
            |n: usize| measured(&format!("(module (func {}))", "(try_table)".repeat(n)));
        assert_eq!(side_by_side(500).terms()[8], 1);
        assert_eq!(side_by_side(5_000).terms()[8], 100);
    }

    #[test]
    fn a_br_table_that_returns_carries_the_results_for_each_entry() {
        let m = measured(
            r#"(module (func (param i32) (result i32 i32 i32)
              (block (block
                (br_table 0 1 2 2 2 1 0 (i32.const 0) (i32.const 0) (i32.const 0) (local.get 0))))
              (i32.const 0) (i32.const 0) (i32.const 0)))"#,
        );
        // The blocks take no values. The three entries that return from the function each
        // carry its three results.
        assert_eq!(m.carried, 3 * 3);
    }

    #[test]
    fn blocks_of_one_value_count_less_among_themselves_than_blocks_of_many() {
        let ones = measured(&format!(
            "(module (func (param i32) {}))",
            "(drop (if (result i32) (local.get 0) (then (i32.const 1)) (else (i32.const 2))))"
                .repeat(2_000)
        ));
        assert_eq!(
            (ones.value_blocks, ones.one_value_blocks, ones.values),
            (2_000, 2_000, 2_000)
        );
        let many = Shape {
            one_value_blocks: 0,
            ..ones
        };
        assert_eq!(
            ones.block_values(),
            2_000 * 2_000 / PER_UNIT_ONE_VALUE_BLOCKS
        );
        assert_eq!(many.block_values(), 2_000 * 2_000 / PER_UNIT_BLOCK_VALUES);
    }

    #[test]
    fn a_blocks_values_count_the_branches_before_its_end() {
        // Three branches, then an if and its else around one more: the one value's block ends
        // after six. A block of two values ends after seven and counts several times over. The
        // function's own one value ends after seven too.
        let m = measured(
            r#"(module
              (type $two (func (result i32 i32)))
              (func (param i32) (result i32)
                (block) (block) (block)
                (if (result i32) (local.get 0) (then (block) (i32.const 1)) (else (i32.const 2)))
                (drop)
                (block (type $two) (i32.const 1) (i32.const 2))
                (drop)))"#,
        );
        assert_eq!(m.value_span, 6 + SEVERAL_VALUES * 2 * 7 + 7);
    }

    /// The engine's checks at a loop's start are blocks as well, and each value set after the loop
    /// has an entry for them too.
    #[test]
    fn a_blocks_values_count_every_block_of_each_loop_before_its_end() {
        let m = measured(
            r#"(module (func (param i32)
                (block) (loop) (loop)
                (if (result i32) (local.get 0) (then (i32.const 1)) (else (i32.const 2)))
                (drop)))"#,
        );
        // The block, the two loops, and the `if` and its `else`.
        assert_eq!(m.branches, 5);
        assert_eq!(m.value_span, 1 + 2 * 7 + 2);
    }

    /// The room is what tells a real lexer's thousands of small choices from a function built to
    /// fill the compiler's memory: one is under it, and the other pays for all it has past it.
    #[test]
    fn values_that_many_branches_come_before_cost_nothing_up_to_the_room_and_much_past_it() {
        let spanning = |value_span: u64| Shape {
            value_span,
            ..Shape::default()
        };
        assert_eq!(spanning(FREE_VALUE_SPAN).cost(), 0);
        let half_again = FREE_VALUE_SPAN + FREE_VALUE_SPAN / 2;
        assert!(spanning(half_again).cost() > DEFAULT_MAX_WASM_FUNCTION_COST);
    }

    #[test]
    fn the_values_of_ifs_count_by_how_deep_the_ifs_nest() {
        let nest = |depth: usize, inner: &str| {
            let open = "(drop (if (result i32) (local.get 0) (then ".repeat(depth);
            let close = " (i32.const 1)) (else (i32.const 2))))".repeat(depth);
            measured(&format!("(module (func (param i32) {open}{inner}{close}))"))
        };
        assert_eq!(nest(10, "").nested_values, (0..10).sum::<u64>());
        // Side by side inside the innermost, ifs add one level, however many there are.
        let beside = "(if (local.get 0) (then))".repeat(50);
        assert_eq!(nest(10, &beside).nested_values, (1..11).sum::<u64>());
        // An `if` that gives no value adds nothing of its own.
        let bare = measured(
            "(module (func (param i32) (if (local.get 0) \
             (then (if (local.get 0) (then) (else))) (else))))",
        );
        assert_eq!(bare.nested_values, 0);
    }

    #[test]
    fn a_functions_parameters_are_among_its_locals() {
        let m = measured("(module (func (param i32 i32 i32) (local i64) (block)))");
        assert_eq!((m.branches, m.locals), (1, 4));
    }

    #[test]
    fn a_function_is_refused_at_the_first_estimate_over_the_limit() {
        // Empty blocks add only to the branches squared: 9,486 of them estimate 1, and the
        // next makes 2. The read stops there, before the blocks after it.
        let blocks = "(block)".repeat(20_000);
        assert_eq!(
            refused(&format!("(module (func {blocks}))"), 1),
            "function 0 of the WebAssembly file has an estimated compile cost of at least 2, \
             over max_wasm_function_cost (1), mostly from 9487 branches"
        );
    }

    #[test]
    fn the_refusal_names_a_function_by_its_index_in_the_file() {
        let blocks = "(block)".repeat(10_000);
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
