#![deny(unsafe_code)]
//! What JavaScript and the library hand each other: error codes, base64, and the numbers
//! JavaScript passes as a number, a bigint's decimal string, or `null`.

use napi::Status;
use serde_json::Value;
use std::time::Duration;
use wasiverse::Error;

/// The largest integer JavaScript holds exactly (`2^53 - 1`).
pub const MAX_JS_SAFE_INTEGER: u64 = 9_007_199_254_740_991;

/// An error whose message starts with its `[ERR_WASIVERSE_*]` code, which the JavaScript layer
/// moves to the error's `code`.
pub fn coded_error(code: &str, msg: impl std::fmt::Display) -> napi::Error {
    napi::Error::new(Status::GenericFailure, format!("[{code}] {msg}"))
}

/// The library's error with its stable code and the library's own message.
pub fn lib_err(err: Error) -> napi::Error {
    let code = format!("ERR_WASIVERSE_{}", err.code());
    let code = code.as_str();
    if let Error::SnapshotFailed {
        reason, completed, ..
    } = &err
    {
        // A refused snapshot carries its reason and the output of the code that ran, or none
        // when no code ran, as base64 JSON after the code; the JavaScript layer reads it back.
        let detail = serde_json::json!({
            "reason": reason,
            "completed": completed.as_ref().map(|o| serde_json::json!({
                "stdoutB64": b64_encode(&o.stdout),
                "stderrB64": b64_encode(&o.stderr),
                "exitCode": o.exit_code,
                "stopped": o.stopped.as_ref().map(wasiverse::StopReason::as_str),
            })),
        });
        let detail = b64_encode(detail.to_string().as_bytes());
        return napi::Error::new(Status::GenericFailure, format!("[{code} {detail}] {err}"));
    }
    if let Error::Invalid { message } = &err {
        let message = in_node_words(message)
            .or_else(|| node_names(message))
            .unwrap_or_else(|| message.clone());
        return coded_error(code, message);
    }
    if let Error::InvalidGrant { message, .. } = &err
        && let Some(message) = import_entry_as_node_writes_it(message)
    {
        return coded_error(code, message);
    }
    if let Error::Store(_) = &err {
        // A store's message may end in a path of the caller's, so only a template with no text
        // of the caller's in it is tried.
        let message = err.to_string();
        if let Some(node) = node_names_whole(&message) {
            return coded_error(code, node);
        }
    }
    coded_error(code, err)
}

/// Each message the engine writes with an option named as Python spells it, beside the same
/// message as a Node caller writes the option. `{n}` stands for a number the engine writes, and
/// `{}` for any other text, the caller's own among it. Only the words before the first `{}` and
/// after the last are rewritten, found from the message's start and from its end, so the
/// caller's text is never read for names, whatever quotes it holds. The first that fits is used.
const NODE_WORDS: [(&str, &str); 22] = [
    (
        "tools and on_host_call cannot be passed together",
        "tools and onHostCall cannot be passed together",
    ),
    (
        "results and host cannot be used together: the displays come through the import that \
         host hands to your function; pass one",
        "results and onHostCall cannot be used together: the displays come through the import \
         that onHostCall answers; pass one",
    ),
    (
        "max_memory_bytes cannot exceed 4 GiB ({n})",
        "maxMemoryBytes cannot exceed 4 GiB ({n})",
    ),
    (
        "the WebAssembly file is {n} bytes, over max_wasm_bytes ({n})",
        "the WebAssembly file is {n} bytes, over maxWasmBytes ({n})",
    ),
    (
        "function {n} of the WebAssembly file has an estimated compile cost of at least {n}, \
         over max_wasm_function_cost ({n}), mostly from {}",
        "function {n} of the WebAssembly file has an estimated compile cost of at least {n}, \
         over maxWasmFunctionCost ({n}), mostly from {}",
    ),
    (
        "import_path= and local_imports= are for the Python program alone",
        "importPath and localImports are for the Python program alone",
    ),
    (
        "local_imports= is for the Python program alone: other programs reach the files beside \
         them by their own rules",
        "localImports is for the Python program alone: other programs reach the files beside \
         them by their own rules",
    ),
    (
        "import_path= is for the Python program alone, not '{}'",
        "importPath is for the Python program alone, not '{}'",
    ),
    (
        "results= is for the Python program alone, not '{}'",
        "results is for the Python program alone, not '{}'",
    ),
    (
        "results= is for the Python program alone, not a WebAssembly file of your own",
        "results is for the Python program alone, not a WebAssembly file of your own",
    ),
    (
        "allow_host_call is for a WebAssembly file of your own; a catalog program's entry says \
         whether it may make host calls",
        "allowHostCall is for a WebAssembly file of your own; a catalog program's entry says \
         whether it may make host calls",
    ),
    (
        "{}: pass local_imports= instead",
        "{}: pass localImports: true instead",
    ),
    (
        "{}: pass results= instead",
        "{}: pass results: true instead",
    ),
    (
        "import_path[{n}]: duplicate import_path '{}'",
        "importPath[{n}]: duplicate importPath '{}'",
    ),
    // Every other refusal of an entry of the import path starts with the entry's place.
    ("import_path[{n}]{}", "importPath[{n}]{}"),
    (
        "grants[{n}]: sandbox_path must be absolute, got '{}'",
        "grants[{n}]: sandboxPath must be absolute, got '{}'",
    ),
    (
        "mounts[{n}]: sandbox_path must be absolute, got '{}'",
        "mounts[{n}]: sandboxPath must be absolute, got '{}'",
    ),
    (
        "{} that max_staged_bytes allows",
        "{} that maxStagedBytes allows",
    ),
    (
        "{}; pass validates_input=True if the tool checks it",
        "{}; pass validatesInput: true if the tool checks it",
    ),
    (
        "{}; pass validates_input=True if the tool checks its own input",
        "{}; pass validatesInput: true if the tool checks its own input",
    ),
    (
        "{}; pass validates_input=True if the tool checks its own input (pattern stays refused: \
         a regular expression run on a program's text can backtrack without end)",
        "{}; pass validatesInput: true if the tool checks its own input (pattern stays refused: \
         a regular expression run on a program's text can backtrack without end)",
    ),
    // The store's shortfall, not a wrong argument, so it comes with the store's code.
    (
        "program download or verification failed: the Python set's MANIFEST does not name \
         local-imports on its x-host-features line; local_imports needs a Python set built with it",
        "program download or verification failed: the Python set's MANIFEST does not name \
         local-imports on its x-host-features line; localImports needs a Python set built with it",
    ),
];

/// A part of a message's template: words, a number, or any text.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Part<'a> {
    Words(&'a str),
    Number,
    Any,
}

/// A template's parts, in order.
fn parts(template: &str) -> Vec<Part<'_>> {
    let mut out = Vec::new();
    let mut rest = template;
    while !rest.is_empty() {
        let next = [("{n}", Part::Number), ("{}", Part::Any)]
            .into_iter()
            .filter_map(|(mark, part)| rest.find(mark).map(|at| (at, mark.len(), part)))
            .min_by_key(|(at, ..)| *at);
        let Some((at, len, part)) = next else {
            out.push(Part::Words(rest));
            break;
        };
        if at > 0 {
            out.push(Part::Words(&rest[..at]));
        }
        out.push(part);
        rest = &rest[at + len..];
    }
    out
}

/// A template's parts before its first `{}`, and after its last, or all of them, and none
/// after, when it has no `{}`.
fn ends<'p, 'a>(parts: &'p [Part<'a>]) -> (&'p [Part<'a>], &'p [Part<'a>]) {
    let first = parts.iter().position(|p| *p == Part::Any);
    let last = parts.iter().rposition(|p| *p == Part::Any);
    match (first, last) {
        (Some(first), Some(last)) => (&parts[..first], &parts[last + 1..]),
        _ => (parts, &[]),
    }
}

/// Where `parts`, words and numbers alone, fit `message` read forward from its start, or
/// backward from its end: the byte where the fit stops, and its numbers in the order written.
fn fit<'m>(parts: &[Part], message: &'m str, forward: bool) -> Option<(usize, Vec<&'m str>)> {
    let mut at = if forward { 0 } else { message.len() };
    let mut numbers = Vec::new();
    let order: Box<dyn Iterator<Item = &Part>> = if forward {
        Box::new(parts.iter())
    } else {
        Box::new(parts.iter().rev())
    };
    for part in order {
        let (before, after) = message.split_at(at);
        match *part {
            Part::Words(words) if forward => {
                after.starts_with(words).then_some(())?;
                at += words.len();
            }
            Part::Words(words) => {
                before.ends_with(words).then_some(())?;
                at -= words.len();
            }
            Part::Number => {
                let digits = if forward {
                    after.bytes().take_while(u8::is_ascii_digit).count()
                } else {
                    before.bytes().rev().take_while(u8::is_ascii_digit).count()
                };
                if digits == 0 {
                    return None;
                }
                let (from, to) = if forward {
                    (at, at + digits)
                } else {
                    (at - digits, at)
                };
                numbers.push(&message[from..to]);
                at = if forward { to } else { from };
            }
            Part::Any => return None,
        }
    }
    if !forward {
        numbers.reverse();
    }
    Some((at, numbers))
}

/// `parts`, words and numbers alone, written with `numbers` in order.
fn written(parts: &[Part], numbers: &[&str], out: &mut String) {
    let mut numbers = numbers.iter();
    for part in parts {
        match part {
            Part::Words(words) => out.push_str(words),
            Part::Number => out.push_str(numbers.next().copied().unwrap_or_default()),
            Part::Any => {}
        }
    }
}

/// `message` as `node` words it, when it fits `python`: the words before the first `{}` and after
/// the last are Node's, and the text between them is kept as it came.
fn in_template(message: &str, python: &str, node: &str) -> Option<String> {
    let (python, node) = (parts(python), parts(node));
    let (head, tail) = ends(&python);
    let (node_head, node_tail) = ends(&node);
    let (head_end, head_numbers) = fit(head, message, true)?;
    let (tail_start, tail_numbers) = fit(tail, message, false)?;
    let whole = !python.contains(&Part::Any);
    if tail_start < head_end || (whole && head_end != message.len()) {
        return None;
    }
    let mut out = String::with_capacity(message.len());
    written(node_head, &head_numbers, &mut out);
    if !whole {
        out.push_str(&message[head_end..tail_start]);
        written(node_tail, &tail_numbers, &mut out);
    }
    Some(out)
}

/// `message` with each option the engine names as Python spells it named as Node spells it, or
/// `None` when it names none, so every message a Node caller reads names the option it wrote.
fn node_names(message: &str) -> Option<String> {
    NODE_WORDS
        .iter()
        .find_map(|(python, node)| in_template(message, python, node))
}

/// `message` as [`node_names`] words it, when it fits a template whole, one that holds numbers
/// at most and no other text.
fn node_names_whole(message: &str) -> Option<String> {
    NODE_WORDS
        .iter()
        .filter(|(python, _)| !python.contains("{}"))
        .find_map(|(python, node)| in_template(message, python, node))
}

/// A refusal of a writable grant over the folder that serves an entry of the import path, with the
/// entry named as Node writes it, or `None` for any other. The entry's place stands between two
/// texts of the caller's, so a message where either holds the same words is left as it came.
fn import_entry_as_node_writes_it(message: &str) -> Option<String> {
    const HEAD: &str = "invalid grant or mount configuration: writable grant '";
    const OVER: &str = "' overlaps import_path[";
    let (grant, entry) = message.split_once(OVER)?;
    let named = grant.starts_with(HEAD) && entry.ends_with(", whose folder holds it)");
    (named && !entry.contains(OVER)).then(|| format!("{grant}' overlaps importPath[{entry}"))
}

/// The core names a limit it refuses as Python spells it. Node names the option in camel case, a
/// time in milliseconds, and `null` for no limit, so the caller reads the name it wrote.
fn in_node_words(message: &str) -> Option<String> {
    let name = message.strip_suffix(" must be positive, or None for no limit")?;
    if name.is_empty() || !name.bytes().all(|b| b.is_ascii_lowercase() || b == b'_') {
        return None;
    }
    let mut camel = String::new();
    let mut upper = false;
    for c in name.chars() {
        if c == '_' {
            upper = true;
        } else if upper {
            camel.push(c.to_ascii_uppercase());
            upper = false;
        } else {
            camel.push(c);
        }
    }
    if matches!(name, "timeout" | "idle_timeout" | "lifetime") {
        camel.push_str("Ms");
    }
    Some(format!("{camel} must be positive, or null for no limit"))
}

/// An argument JavaScript passed wrongly, with the code the library gives a wrong argument.
pub fn invalid(msg: impl std::fmt::Display) -> napi::Error {
    coded_error("ERR_WASIVERSE_INVALID", msg)
}

/// Encode bytes as standard base64.
pub fn b64_encode(input: &[u8]) -> String {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(T[((triple >> 18) & 0x3f) as usize] as char);
        out.push(T[((triple >> 12) & 0x3f) as usize] as char);
        out.push(if chunk.len() > 1 {
            T[((triple >> 6) & 0x3f) as usize] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            T[(triple & 0x3f) as usize] as char
        } else {
            '='
        });
    }
    out
}

/// Decode standard base64.
pub fn b64_decode(s: &str) -> napi::Result<Vec<u8>> {
    let bytes: Vec<u8> = s.bytes().filter(|b| !b.is_ascii_whitespace()).collect();
    if !bytes.len().is_multiple_of(4) {
        return Err(coded_error(
            "ERR_WASIVERSE_PROTOCOL",
            "invalid base64 length",
        ));
    }
    let mut out = Vec::with_capacity((bytes.len() / 4) * 3);
    for chunk in bytes.as_chunks::<4>().0 {
        let v0 = b64_val(chunk[0])?;
        let v1 = b64_val(chunk[1])?;
        let p2 = chunk[2] == b'=';
        let p3 = chunk[3] == b'=';
        let v2 = if p2 { 0 } else { b64_val(chunk[2])? };
        let v3 = if p3 { 0 } else { b64_val(chunk[3])? };
        let triple = ((v0 as u32) << 18) | ((v1 as u32) << 12) | ((v2 as u32) << 6) | (v3 as u32);
        out.push(((triple >> 16) & 0xff) as u8);
        if !p2 {
            out.push(((triple >> 8) & 0xff) as u8);
        }
        if !p3 {
            out.push((triple & 0xff) as u8);
        }
    }
    Ok(out)
}

fn b64_val(b: u8) -> napi::Result<u8> {
    match b {
        b'A'..=b'Z' => Ok(b - b'A'),
        b'a'..=b'z' => Ok(b - b'a' + 26),
        b'0'..=b'9' => Ok(b - b'0' + 52),
        b'+' => Ok(62),
        b'/' => Ok(63),
        _ => Err(coded_error(
            "ERR_WASIVERSE_PROTOCOL",
            "invalid base64 character",
        )),
    }
}

/// 2^64, the first float no `u64` holds.
const U64_END: f64 = 18_446_744_073_709_551_616.0;

/// A non-negative integer given as a number or a bigint's decimal string.
pub fn u64_of(v: &Value, field: &str) -> napi::Result<u64> {
    match v {
        Value::Number(n) => {
            if let Some(u) = n.as_u64() {
                return Ok(u);
            }
            match n.as_f64() {
                // A float at or past 2^64 would saturate to the top, so it is refused.
                Some(f) if f >= U64_END => Err(invalid(format!(
                    "{field} must be at most {}; got {f}",
                    u64::MAX
                ))),
                Some(f) if f.is_finite() && f >= 0.0 && f.fract() == 0.0 => Ok(f as u64),
                _ => Err(invalid(format!("{field} must be a non-negative integer"))),
            }
        }
        Value::String(s) => s
            .parse::<u64>()
            .map_err(|_| invalid(format!("{field} string '{s}' is not a valid u64"))),
        _ => Err(invalid(format!(
            "{field} must be an integer, bigint, or decimal string"
        ))),
    }
}

/// A limit the options may leave out (its default), set to `null` (none), or give.
pub fn limit(opts: &Value, field: &str, default: Option<u64>) -> napi::Result<Option<u64>> {
    match opts.get(field) {
        None => Ok(default),
        Some(Value::Null) => Ok(None),
        Some(v) => u64_of(v, field).map(Some),
    }
}

/// A limit in bytes, as [`limit`] reads it.
pub fn limit_usize(
    opts: &Value,
    field: &str,
    default: Option<usize>,
) -> napi::Result<Option<usize>> {
    limit(opts, field, default.map(|d| d as u64))?
        .map(|u| usize::try_from(u).map_err(|_| invalid(format!("{field} is too large"))))
        .transpose()
}

/// A time in milliseconds the options may leave out (its default), set to `null` (none), or
/// give, finite and above 0.
pub fn millis(
    opts: &Value,
    field: &str,
    default: Option<Duration>,
) -> napi::Result<Option<Duration>> {
    match opts.get(field) {
        None => Ok(default),
        Some(Value::Null) => Ok(None),
        Some(v) => match v.as_f64() {
            Some(ms) if ms.is_finite() && ms > 0.0 => duration_of_ms(field, ms).map(Some),
            _ => Err(invalid(format!(
                "{field} must be finite and positive, or null for no limit"
            ))),
        },
    }
}

/// Milliseconds as a duration, finite and not negative, refused by name when no duration holds
/// them, so no value a caller passes can end the process as it is converted.
pub fn duration_of_ms(field: &str, ms: f64) -> napi::Result<Duration> {
    Duration::try_from_secs_f64(ms / 1000.0)
        .map_err(|_| invalid(format!("{field} is too large: {ms} milliseconds")))
}

/// Options JavaScript sent as JSON text. Text carries only the keys an object holds as its own,
/// and no value JSON cannot carry, so nothing the caller's objects inherit is read here.
pub fn options_of(text: &str) -> napi::Result<Value> {
    serde_json::from_str(text).map_err(|e| invalid(format!("options that are not JSON: {e}")))
}

/// A string field, if present.
pub fn text<'a>(opts: &'a Value, field: &str) -> Option<&'a str> {
    opts.get(field).and_then(Value::as_str)
}

/// A JavaScript number for a count that may pass `2^53 - 1`.
pub fn js_count(n: u64) -> Value {
    Value::from(n.min(MAX_JS_SAFE_INTEGER))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_time_no_duration_holds_is_refused_by_name() {
        for ms in [1e300, f64::MAX, 2f64.powi(64) * 1000.0] {
            let err = millis(&json!({ "timeoutMs": ms }), "timeoutMs", None).unwrap_err();
            assert!(
                err.reason.contains("timeoutMs is too large"),
                "{}",
                err.reason
            );
            assert!(duration_of_ms("t: timeoutMs", ms).is_err());
        }
        let five = millis(&json!({ "timeoutMs": 5.0 }), "timeoutMs", None).unwrap();
        assert_eq!(five, Some(Duration::from_millis(5)));
    }

    #[test]
    fn a_limit_the_core_refuses_is_named_as_node_spells_it() {
        let said = |m: &str| in_node_words(&format!("{m} must be positive, or None for no limit"));
        assert_eq!(
            said("max_open_files").unwrap(),
            "maxOpenFiles must be positive, or null for no limit"
        );
        assert_eq!(
            said("idle_timeout").unwrap(),
            "idleTimeoutMs must be positive, or null for no limit"
        );
        assert_eq!(
            said("lifetime").unwrap(),
            "lifetimeMs must be positive, or null for no limit"
        );
        assert_eq!(
            said("max_wasm_function_cost").unwrap(),
            "maxWasmFunctionCost must be positive, or null for no limit"
        );
        assert_eq!(said("Max wasm"), None);
        assert_eq!(in_node_words("max_memory_bytes cannot exceed 4 GiB"), None);
    }

    /// The refusal of a writable grant over an import path entry's folder names the entry as Node
    /// writes it, and keeps the caller's paths as they are.
    #[test]
    fn a_grant_over_an_import_path_entry_names_it_as_node_writes_it() {
        let said = |of: &str| {
            format!(
                "invalid grant or mount configuration: writable grant '/data/import_path[0]' overlaps {of}[1] '/lib' (served by grants[0], whose folder holds it)"
            )
        };
        assert_eq!(
            import_entry_as_node_writes_it(&said("import_path")),
            Some(said("importPath"))
        );
        for kept in [
            "invalid grant or mount configuration: writable grant '/a' overlaps the store",
            "invalid grant or mount configuration: writable grant '/a' overlaps import_path[0] '/b' overlaps import_path[1] '/c' (served by grants[0], whose folder holds it)",
        ] {
            assert_eq!(import_entry_as_node_writes_it(kept), None, "{kept}");
        }
    }

    /// Every option a refusal names is named as Node spells it, and the caller's own text is
    /// kept as it is, whatever names, quotes, or apostrophes it holds.
    #[test]
    fn a_refusal_names_each_option_as_node_spells_it() {
        let cases = [
            (
                "tools and on_host_call cannot be passed together",
                "tools and onHostCall cannot be passed together",
            ),
            (
                "the WebAssembly file is 120 bytes, over max_wasm_bytes (100)",
                "the WebAssembly file is 120 bytes, over maxWasmBytes (100)",
            ),
            (
                "function 3 of the WebAssembly file has an estimated compile cost of at least 9, \
                 over max_wasm_function_cost (8), mostly from 2000 branches",
                "function 3 of the WebAssembly file has an estimated compile cost of at least 9, \
                 over maxWasmFunctionCost (8), mostly from 2000 branches",
            ),
            (
                "import_path= and local_imports= are for the Python program alone",
                "importPath and localImports are for the Python program alone",
            ),
            (
                "import_path[0] 'max_wasm_bytes/on_host_call' is not a folder",
                "importPath[0] 'max_wasm_bytes/on_host_call' is not a folder",
            ),
            (
                "import_path[0] '/it's/max_memory_bytes': no grant serves it",
                "importPath[0] '/it's/max_memory_bytes': no grant serves it",
            ),
            (
                "import_path[12]: duplicate import_path ''import_path[1]: duplicate import_path ''",
                "importPath[12]: duplicate importPath ''import_path[1]: duplicate import_path ''",
            ),
            (
                "grants[3]: sandbox_path must be absolute, got 'it's/sandbox_path'",
                "grants[3]: sandboxPath must be absolute, got 'it's/sandbox_path'",
            ),
            (
                "mounts[0] at '/a' that max_staged_bytes allows': its starting files hold 2 \
                 bytes, more than the 1 that max_staged_bytes allows",
                "mounts[0] at '/a' that max_staged_bytes allows': its starting files hold 2 \
                 bytes, more than the 1 that maxStagedBytes allows",
            ),
            (
                "max_memory_bytes cannot exceed 4 GiB (4294967296)",
                "maxMemoryBytes cannot exceed 4 GiB (4294967296)",
            ),
            (
                "max_tool: input schema: #/a: the keyword 'it's validates_input=True' is outside \
                 the subset the runner checks; pass validates_input=True if the tool checks its \
                 own input",
                "max_tool: input schema: #/a: the keyword 'it's validates_input=True' is outside \
                 the subset the runner checks; pass validatesInput: true if the tool checks its \
                 own input",
            ),
        ];
        for (python, node) in cases {
            assert_eq!(node_names(python).as_deref(), Some(node), "{python}");
        }
        for kept in [
            "a max_wasm_bytesx is no option",
            "invalid env key 'it's max_memory_bytes='",
            "env['it's_max_memory_bytes'] must not contain a NUL character",
            "max_memory_bytes cannot exceed 4 GiB (4294967296) or more",
            "import_path[x] is no place",
            "the WebAssembly file is 120 bytes, over max_wasm_bytes (100",
        ] {
            assert_eq!(node_names(kept), None, "{kept}");
        }
    }

    /// Each template and its Node words have the same holes in the same order, and the same text
    /// from the first free hole to the last, which a message keeps as it came.
    #[test]
    fn each_template_keeps_its_holes() {
        for (python, node) in NODE_WORDS {
            let (python, node) = (parts(python), parts(node));
            fn holes<'a>(parts: &[Part<'a>]) -> Vec<Part<'a>> {
                parts
                    .iter()
                    .filter(|p| !matches!(p, Part::Words(_)))
                    .copied()
                    .collect()
            }
            assert_eq!(holes(&python), holes(&node), "{python:?}");
            fn middle<'a>(parts: &[Part<'a>]) -> Vec<Part<'a>> {
                let (head, tail) = ends(parts);
                parts[head.len()..parts.len() - tail.len()].to_vec()
            }
            assert_eq!(middle(&python), middle(&node), "{python:?}");
            assert_ne!(python, node, "{python:?}");
        }
    }

    /// A module of one function that holds `branches` conditional branches to its end, one after
    /// another, which is a shape the compile estimate charges for. It is written byte by byte so
    /// no compiler of text is needed.
    fn module_of_branches(branches: usize) -> Vec<u8> {
        fn leb(mut n: usize, out: &mut Vec<u8>) {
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
        let mut body = vec![0x00];
        for _ in 0..branches {
            // i32.const 0, br_if 0
            body.extend([0x41, 0x00, 0x0d, 0x00]);
        }
        body.push(0x0b);
        let mut code = vec![0x01];
        leb(body.len(), &mut code);
        code.extend(body);
        let mut out = b"\0asm\x01\0\0\0".to_vec();
        out.extend([
            0x01, 0x04, 0x01, 0x60, 0x00, 0x00, 0x03, 0x02, 0x01, 0x00, 0x0a,
        ]);
        leb(code.len(), &mut out);
        out.extend(code);
        out
    }

    /// The words of a message that name an option as Python spells it: a name with an
    /// underscore, a name written with `=`, or Python's `True` or `None`.
    fn python_words(message: &str) -> Vec<&str> {
        message
            .split(|c: char| !(c.is_ascii_alphanumeric() || c == '_' || c == '='))
            .filter(|w| w.contains('_') || w.ends_with('=') || matches!(*w, "True" | "None"))
            .collect()
    }

    /// Every template is held to the engine's own words: each is met by a real refusal the
    /// engine writes, through the front door Node calls, and a Node caller reads it naming each
    /// option as Node spells it. A reworded engine message, or a template with no refusal here,
    /// fails this test. Every refusal comes before a file of a program is read, so a store that
    /// holds nothing serves.
    #[test]
    fn each_template_is_the_engines_own_message_and_reads_in_node_words() {
        use std::collections::BTreeMap;
        use wasiverse::results::Results;
        use wasiverse::tools::{Tool, Value as ToolValue};
        use wasiverse::{
            Grant, Mount, MountSource, OnHostCall, RunOptions, Wasiverse, WasiverseOptions,
        };

        let dir =
            std::env::temp_dir().join(format!("wasiverse-node-templates-{}", std::process::id()));
        let mut options = WasiverseOptions::default();
        options.store = Some(dir.join("store"));
        options.cache = wasiverse::Cache::Off;
        let wv = Wasiverse::with_options(options).unwrap();
        let small = module_of_branches(1);
        let costly = module_of_branches(3000);
        let host = || Some(OnHostCall::new(|_| None));
        let tool = |schema: &str| {
            Tool::builder("t", "T.", ToolValue::parse(schema).unwrap(), |_| {
                Ok(ToolValue::Null)
            })
        };
        let run = |program: &str, args: &[&str], set: &dyn Fn(&mut RunOptions)| {
            let mut opts = RunOptions::default();
            set(&mut opts);
            wv.run(program, args, opts).expect_err("refused")
        };
        let wasm = |module: &[u8], set: &dyn Fn(&mut RunOptions)| {
            let mut opts = RunOptions::default();
            set(&mut opts);
            wv.run_wasm(module, &["m"], opts).expect_err("refused")
        };
        let schema = |text: &str| tool(text).build().expect_err("refused");

        // Each template's engine words, the real refusal that writes them, and the names a Node
        // caller reads in it.
        let rows: Vec<(&str, Error, &[&str])> = vec![
            (
                "tools and on_host_call cannot be passed together",
                wasm(&small, &|o| {
                    o.tools = vec![tool(r#"{"type": "object"}"#).build().unwrap()];
                    o.on_host_call = host();
                }),
                &["onHostCall"],
            ),
            (
                "results and host cannot be used together: the displays come through the import \
                 that host hands to your function; pass one",
                run("python", &[], &|o| {
                    o.results = Results::Values;
                    o.on_host_call = host();
                }),
                &["onHostCall"],
            ),
            (
                "max_memory_bytes cannot exceed 4 GiB ({n})",
                wasm(&small, &|o| o.max_memory_bytes = Some((4 << 30) + 1)),
                &["maxMemoryBytes"],
            ),
            (
                "the WebAssembly file is {n} bytes, over max_wasm_bytes ({n})",
                wasm(&small, &|o| o.max_wasm_bytes = Some(10)),
                &["maxWasmBytes"],
            ),
            (
                "function {n} of the WebAssembly file has an estimated compile cost of at least \
                 {n}, over max_wasm_function_cost ({n}), mostly from {}",
                wasm(&costly, &|o| o.max_wasm_function_cost = Some(1)),
                &["maxWasmFunctionCost"],
            ),
            // Node refuses both options as unknown for a module of the caller's own before the
            // engine sees them, so this refusal reaches no Node caller today. It is held to the
            // engine's words all the same, so the table never keeps a stale line.
            (
                "import_path= and local_imports= are for the Python program alone",
                wasm(&small, &|o| o.local_imports = true),
                &["importPath", "localImports"],
            ),
            (
                "local_imports= is for the Python program alone: other programs reach the files \
                 beside them by their own rules",
                run("jq", &[], &|o| o.local_imports = true),
                &["localImports"],
            ),
            (
                "import_path= is for the Python program alone, not '{}'",
                run("jq", &[], &|o| o.import_path = vec!["/lib".into()]),
                &["importPath"],
            ),
            (
                "results= is for the Python program alone, not '{}'",
                run("jq", &[], &|o| o.results = Results::Values),
                &["results"],
            ),
            (
                "results= is for the Python program alone, not a WebAssembly file of your own",
                wasm(&small, &|o| o.results = Results::Values),
                &["results"],
            ),
            // Node refuses this option as unknown for a catalog program before the engine sees
            // it, so this refusal too reaches no Node caller today.
            (
                "allow_host_call is for a WebAssembly file of your own; a catalog program's entry \
                 says whether it may make host calls",
                run("jq", &[], &|o| o.allow_host_call = true),
                &["allowHostCall"],
            ),
            (
                "{}: pass local_imports= instead",
                run("python", &["-Xhost-local-imports"], &|_| {}),
                &["localImports"],
            ),
            (
                "{}: pass results= instead",
                run("python", &["-Xhost-results"], &|_| {}),
                &["results"],
            ),
            (
                "import_path[{n}]: duplicate import_path '{}'",
                run("python", &[], &|o| {
                    o.import_path = vec!["/lib".into(), "/lib".into()];
                    o.grants = vec![Grant::read_only(&dir, "/lib")];
                }),
                &["importPath"],
            ),
            (
                "import_path[{n}]{}",
                run("python", &[], &|o| o.import_path = vec!["lib".into()]),
                &["importPath"],
            ),
            (
                "grants[{n}]: sandbox_path must be absolute, got '{}'",
                wasm(&small, &|o| o.grants = vec![Grant::read_only(&dir, "lib")]),
                &["sandboxPath"],
            ),
            (
                "mounts[{n}]: sandbox_path must be absolute, got '{}'",
                wasm(&small, &|o| {
                    o.mounts = vec![Mount::read_only(
                        MountSource::Memory(BTreeMap::new()),
                        "lib",
                    )];
                }),
                &["sandboxPath"],
            ),
            (
                "{} that max_staged_bytes allows",
                wasm(&small, &|o| {
                    let files = BTreeMap::from([("s".to_string(), b"xx".to_vec())]);
                    o.mounts = vec![Mount::read_only(MountSource::Memory(files), "/a")];
                    o.max_staged_bytes = Some(1);
                }),
                &["maxStagedBytes"],
            ),
            (
                "{}; pass validates_input=True if the tool checks it",
                schema(
                    r#"{"type": "object", "properties": {"a": {"type": "number", "multipleOf": -1}}}"#,
                ),
                &["validatesInput: true"],
            ),
            (
                "{}; pass validates_input=True if the tool checks its own input",
                schema(r#"{"type": "object", "unknownWord": 1}"#),
                &["validatesInput: true"],
            ),
            (
                "{}; pass validates_input=True if the tool checks its own input (pattern stays \
                 refused: a regular expression run on a program's text can backtrack without end)",
                schema(
                    r#"{"type": "object", "properties": {"a": {"type": "string", "pattern": "x"}}}"#,
                ),
                &["validatesInput: true"],
            ),
            // The store holds no Python set, so none names local imports.
            (
                "program download or verification failed: the Python set's MANIFEST does not \
                 name local-imports on its x-host-features line; local_imports needs a Python set \
                 built with it",
                run("python", &[], &|o| o.local_imports = true),
                &["localImports"],
            ),
        ];

        for (i, (python, _)) in NODE_WORDS.iter().enumerate() {
            let held = rows.iter().filter(|(row, ..)| row == python).count();
            assert_eq!(held, 1, "template {i} has {held} rows, not one: {python}");
        }
        assert_eq!(rows.len(), NODE_WORDS.len(), "a row names no template");
        for (template, err, names) in rows {
            let engine = err.to_string();
            let first = NODE_WORDS
                .iter()
                .position(|(python, node)| in_template(&engine, python, node).is_some());
            assert_eq!(
                first.map(|i| NODE_WORDS[i].0),
                Some(template),
                "the engine's own message is not its template's: {engine}"
            );
            let reason = lib_err(err).reason;
            let read = reason
                .split_once("] ")
                .map_or(reason.as_str(), |(_, rest)| rest);
            for name in names {
                assert!(read.contains(name), "{read} names no {name}");
            }
            assert_eq!(python_words(read), Vec::<&str>::new(), "{read}");
        }
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn a_count_no_u64_holds_is_refused_and_never_saturates() {
        for n in [1e300, 2f64.powi(64)] {
            let err = u64_of(&json!(n), "maxFuel").unwrap_err();
            assert!(
                err.reason.contains("must be at most 18446744073709551615"),
                "{}",
                err.reason
            );
        }
        let top_float = 2f64.powi(64) - 2048.0;
        assert_eq!(
            u64_of(&json!(top_float), "maxFuel").unwrap(),
            top_float as u64
        );
    }
}
