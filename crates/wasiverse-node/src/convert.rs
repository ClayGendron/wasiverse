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
        let message = in_node_words(message).unwrap_or_else(|| node_names(message));
        return coded_error(code, message);
    }
    coded_error(code, err)
}

/// The options the core names in a refusal as Python spells them, and Node's name for each. A
/// name Python writes as a keyword, such as `local_imports=`, is one too.
const NODE_NAMES: [(&str, &str); 6] = [
    ("import_path", "importPath"),
    ("local_imports", "localImports"),
    ("max_memory_bytes", "maxMemoryBytes"),
    ("max_wasm_bytes", "maxWasmBytes"),
    ("max_wasm_function_cost", "maxWasmFunctionCost"),
    ("on_host_call", "onHostCall"),
];

/// `message` with each option the core names as Python spells it named as Node spells it, so
/// every message a Node caller reads names the option it wrote. Text in single quotes is the
/// caller's own, such as a path, and is left as it is.
fn node_names(message: &str) -> String {
    let mut out = String::with_capacity(message.len());
    let mut quoted = false;
    let mut rest = message;
    while let Some(c) = rest.chars().next() {
        if c == '\'' {
            quoted = !quoted;
        }
        let word_len = rest
            .find(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_'))
            .unwrap_or(rest.len());
        if quoted || word_len == 0 {
            out.push(c);
            rest = &rest[c.len_utf8()..];
            continue;
        }
        let word = &rest[..word_len];
        rest = &rest[word_len..];
        match NODE_NAMES.iter().find(|(python, _)| *python == word) {
            Some((_, node)) => {
                out.push_str(node);
                // A keyword's `=` is Python's way to pass it, which Node has not.
                if let Some(after) = rest.strip_prefix('=') {
                    rest = after;
                }
            }
            None => out.push_str(word),
        }
    }
    out
}

/// The core names a limit it refuses as Python spells it. Node names the option in camel case, a
/// time in milliseconds, and `null` for no limit, so the caller reads the name it wrote.
fn in_node_words(message: &str) -> Option<String> {
    // Starting files past the limit of the memory mounts are refused by the option's name.
    if let Some(words) = message.strip_suffix(" that max_staged_bytes allows") {
        return Some(format!("{words} that maxStagedBytes allows"));
    }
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

    /// Every option a refusal names is named as Node spells it, and the caller's own text in
    /// quotes is kept as it is.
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
                "max_memory_bytes cannot exceed 4 GiB (4294967296)",
                "maxMemoryBytes cannot exceed 4 GiB (4294967296)",
            ),
            (
                "a max_wasm_bytesx is no option",
                "a max_wasm_bytesx is no option",
            ),
        ];
        for (python, node) in cases {
            assert_eq!(node_names(python), node, "{python}");
        }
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
