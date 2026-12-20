#![forbid(unsafe_code)]
//! What a WebAssembly file of the caller's own may hold before it is compiled.
//!
//! Compiling runs before the program does, and nothing stops it: not the time limit, not the
//! memory limit, not a cancel. A file is trusted to compile. These bounds are what a cheap read of
//! the file can refuse before the compiler sees it. They bound the file's size, and the two
//! measures of one function that make the compiler's work grow faster than the function does:
//! its blocks, and its blocks times its locals. They do not bound the compile's time. A file of
//! many functions, each under the bounds, still takes time and memory in proportion to its size.

use wasmparser::{CompositeInnerType, Operator, Parser, Payload, WasmFeatures};

/// The largest WebAssembly file a call compiles by default: 128 MiB. The largest program
/// wasiverse ships, Python, is about 112 MB.
pub const DEFAULT_MAX_WASM_BYTES: usize = 128 * 1024 * 1024;

/// The most blocks one function may hold by default. A block is a `block`, `loop`, `if`, `try`,
/// or `try_table`. The compiler's work on a function grows with the square of its blocks. The
/// largest count in the Python wasiverse ships is 4,491.
pub const DEFAULT_MAX_WASM_BLOCKS: u64 = 10_000;

/// The most block locals one function may hold by default: its blocks times its locals, its
/// parameters among them. The compiler's work on a function grows with this product. The
/// largest in the Python wasiverse ships is about 370,000.
pub const DEFAULT_MAX_WASM_BLOCK_LOCALS: u64 = 1_000_000;

/// The bounds a file of the caller's own is held to before it is compiled. `None` lifts one.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WasmLimits {
    pub max_bytes: Option<usize>,
    pub max_blocks: Option<u64>,
    pub max_block_locals: Option<u64>,
}

impl Default for WasmLimits {
    fn default() -> Self {
        Self {
            max_bytes: Some(DEFAULT_MAX_WASM_BYTES),
            max_blocks: Some(DEFAULT_MAX_WASM_BLOCKS),
            max_block_locals: Some(DEFAULT_MAX_WASM_BLOCK_LOCALS),
        }
    }
}

/// One function's measures, as the read found them.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
struct Measures {
    blocks: u64,
    locals: u64,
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
    if limits.max_blocks.is_none() && limits.max_block_locals.is_none() {
        return Ok(());
    }
    let mut parser = Parser::new(0);
    parser.set_features(WasmFeatures::all());
    // The parameter count of each function type, by type index, and the type of each function
    // the file defines, in the order of its bodies.
    let mut params: Vec<u64> = Vec::new();
    let mut defined: Vec<u32> = Vec::new();
    let mut body = 0usize;
    for payload in parser.parse_all(wasm) {
        let Ok(payload) = payload else {
            return Ok(());
        };
        match payload {
            Payload::TypeSection(reader) => {
                for group in reader.into_iter().flatten() {
                    for sub in group.into_types() {
                        let count = match sub.composite_type.inner {
                            CompositeInnerType::Func(ref f) => f.params().len(),
                            _ => 0,
                        };
                        params.push(count as u64);
                    }
                }
            }
            Payload::FunctionSection(reader) => {
                defined.extend(reader.into_iter().flatten());
            }
            Payload::CodeSectionEntry(entry) => {
                let own = defined
                    .get(body)
                    .and_then(|t| params.get(*t as usize))
                    .copied()
                    .unwrap_or(0);
                let measured = measure(&entry, own);
                check_function(body, measured, limits)?;
                body += 1;
            }
            _ => {}
        }
    }
    Ok(())
}

fn measure(entry: &wasmparser::FunctionBody<'_>, params: u64) -> Measures {
    let mut m = Measures {
        blocks: 0,
        locals: params,
    };
    if let Ok(reader) = entry.get_locals_reader() {
        for local in reader {
            let Ok((count, _)) = local else { break };
            m.locals = m.locals.saturating_add(u64::from(count));
        }
    }
    if let Ok(mut ops) = entry.get_operators_reader() {
        while !ops.eof() {
            match ops.read() {
                Ok(
                    Operator::Block { .. }
                    | Operator::Loop { .. }
                    | Operator::If { .. }
                    | Operator::Try { .. }
                    | Operator::TryTable { .. },
                ) => m.blocks += 1,
                Ok(_) => {}
                Err(_) => break,
            }
        }
    }
    m
}

fn check_function(index: usize, m: Measures, limits: &WasmLimits) -> Result<(), String> {
    if let Some(max) = limits.max_blocks
        && m.blocks > max
    {
        return Err(format!(
            "function {index} of the WebAssembly file holds {} blocks, over max_wasm_blocks \
             ({max})",
            m.blocks
        ));
    }
    let product = m.blocks.saturating_mul(m.locals);
    if let Some(max) = limits.max_block_locals
        && product > max
    {
        return Err(format!(
            "function {index} of the WebAssembly file holds {} blocks and {} locals, {product} \
             block locals, over max_wasm_block_locals ({max})",
            m.blocks, m.locals
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn measured(wat: &str) -> Measures {
        let wasm = wat::parse_str(wat).unwrap();
        let mut found = None;
        for payload in Parser::new(0).parse_all(&wasm) {
            if let Ok(Payload::CodeSectionEntry(entry)) = payload {
                found = Some(measure(&entry, 0));
            }
        }
        found.unwrap()
    }

    #[test]
    fn every_kind_of_block_and_every_local_is_counted() {
        let m = measured(
            "(module (func (local i32 i64) (local f32)
               (block (loop (if (i32.const 0) (then (nop)))))
               (try_table (nop))))",
        );
        assert_eq!(
            m,
            Measures {
                blocks: 4,
                locals: 3
            }
        );
    }

    #[test]
    fn a_functions_parameters_are_among_its_locals() {
        let wasm = wat::parse_str(
            "(module (func (param i32 i32 i32) (local i64) (block)) (func (block) (block)))",
        )
        .unwrap();
        let limits = |max_block_locals| WasmLimits {
            max_block_locals: Some(max_block_locals),
            ..WasmLimits::default()
        };
        assert!(check_wasm_limits(&wasm, &limits(4)).is_ok());
        let refused = check_wasm_limits(&wasm, &limits(3)).unwrap_err();
        assert!(refused.starts_with("function 0 "), "{refused}");
    }

    #[test]
    fn a_file_the_read_cannot_parse_is_left_to_the_compiler() {
        let limits = WasmLimits {
            max_blocks: Some(0),
            ..WasmLimits::default()
        };
        assert!(check_wasm_limits(b"not a module", &limits).is_ok());
        assert!(check_wasm_limits(b"\0asm\x01\0\0\0\x0a\xff", &limits).is_ok());
    }
}
