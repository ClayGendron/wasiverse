#![forbid(unsafe_code)]
//! Strict pre-instantiation import validator enforcing the two-channel sandbox wall:
//! only the 46 `wasi_snapshot_preview1` functions and the single host door function are permitted.

use crate::error::CoreError;
use wasiverse_wasi_p1::ALL_WASI_P1_FUNCTIONS;
use wasmtime::{ExternType, Module, ValType};

/// Canonical host door module and function names.
pub const HOST_DOOR_MODULE: &str = "wasiverse_host";
pub const LEGACY_HOST_DOOR_MODULE: &str = "host";
pub const HOST_DOOR_FUNC: &str = "call";

/// Validate every import declared by `module` before linking or instantiating.
///
/// Rejects every non-function import (memories, tables, globals, tags) and every function import
/// outside the 46 WASI preview1 functions and the single host door (`wasiverse_host::call` or
/// legacy alias `host::call` with signature `(i32, i32, i32, i32) -> i32`).
pub fn validate_imports(module: &Module, allow_host_call: bool) -> Result<(), CoreError> {
    for import in module.imports() {
        let mod_name = import.module();
        let name = import.name();
        let ty = import.ty();

        let func_ty = match ty {
            ExternType::Func(f) => f,
            ExternType::Global(_) => {
                return Err(CoreError::DisallowedImport {
                    module: mod_name.to_string(),
                    name: name.to_string(),
                    reason: "global imports are forbidden".to_string(),
                });
            }
            ExternType::Table(_) => {
                return Err(CoreError::DisallowedImport {
                    module: mod_name.to_string(),
                    name: name.to_string(),
                    reason: "table imports are forbidden".to_string(),
                });
            }
            ExternType::Memory(_) => {
                return Err(CoreError::DisallowedImport {
                    module: mod_name.to_string(),
                    name: name.to_string(),
                    reason: "memory imports are forbidden".to_string(),
                });
            }
            ExternType::Tag(_) => {
                return Err(CoreError::DisallowedImport {
                    module: mod_name.to_string(),
                    name: name.to_string(),
                    reason: "exception tag imports are forbidden".to_string(),
                });
            }
        };

        if mod_name == "wasi_snapshot_preview1" {
            if !ALL_WASI_P1_FUNCTIONS.contains(&name) {
                return Err(CoreError::DisallowedImport {
                    module: mod_name.to_string(),
                    name: name.to_string(),
                    reason: "not a recognized WASI preview1 function".to_string(),
                });
            }
            continue;
        }

        if (mod_name == HOST_DOOR_MODULE || mod_name == LEGACY_HOST_DOOR_MODULE)
            && name == HOST_DOOR_FUNC
        {
            if !allow_host_call {
                return Err(CoreError::DisallowedImport {
                    module: mod_name.to_string(),
                    name: name.to_string(),
                    reason: "the host call import is not enabled for this run".to_string(),
                });
            }
            let params_ok =
                func_ty.params().len() == 4 && func_ty.params().all(|p| matches!(p, ValType::I32));
            let results_ok = func_ty.results().len() == 1
                && func_ty.results().all(|r| matches!(r, ValType::I32));
            if !params_ok || !results_ok {
                return Err(CoreError::DisallowedImport {
                    module: mod_name.to_string(),
                    name: name.to_string(),
                    reason: "the host call signature must be (i32, i32, i32, i32) -> i32"
                        .to_string(),
                });
            }
            continue;
        }

        return Err(CoreError::DisallowedImport {
            module: mod_name.to_string(),
            name: name.to_string(),
            reason: "only wasi_snapshot_preview1 and the host call may be imported".to_string(),
        });
    }
    Ok(())
}

/// WebAssembly binary section ID for the `start` section.
const WASM_START_SECTION_ID: u8 = 8;

/// Inspect raw WebAssembly binary bytes and return `true` if a `start` section (section ID 8) is
/// present or if the binary header/section framing cannot be parsed cleanly (fail-closed).
pub fn wasm_has_start_section(wasm_bytes: &[u8]) -> bool {
    if wasm_bytes.len() < 8 || &wasm_bytes[..8] != b"\0asm\x01\0\0\0" {
        return true;
    }
    let mut pos = 8usize;
    while pos < wasm_bytes.len() {
        let section_id = wasm_bytes[pos];
        pos += 1;
        let Some((payload_len, next_pos)) = read_leb128_u32_slice(wasm_bytes, pos) else {
            return true;
        };
        pos = next_pos;
        let len = payload_len as usize;
        if section_id == WASM_START_SECTION_ID {
            return true;
        }
        let Some(end) = pos.checked_add(len) else {
            return true;
        };
        if end > wasm_bytes.len() {
            return true;
        }
        pos = end;
    }
    false
}

/// Stream section headers of a `.wasm` file on disk and return `true` if a `start` section
/// (section ID 8) is present or if reading/framing fails (fail-closed).
pub fn wasm_file_has_start_section(path: &std::path::Path) -> bool {
    use std::io::{Read, Seek, SeekFrom};

    let Ok(mut file) = crate::platform::open_readonly_file(path) else {
        return true;
    };
    let Ok(file_len) = file.metadata().map(|m| m.len()) else {
        return true;
    };
    let mut header = [0u8; 8];
    if file.read_exact(&mut header).is_err() || &header != b"\0asm\x01\0\0\0" {
        return true;
    }
    let mut pos = 8u64;
    while pos < file_len {
        let mut id_buf = [0u8; 1];
        if file.read_exact(&mut id_buf).is_err() {
            return true;
        }
        pos += 1;
        let Some((payload_len, leb_bytes)) = read_leb128_u32_reader(&mut file) else {
            return true;
        };
        pos = match pos.checked_add(leb_bytes) {
            Some(p) => p,
            None => return true,
        };
        if id_buf[0] == WASM_START_SECTION_ID {
            return true;
        }
        let Some(next_pos) = pos.checked_add(u64::from(payload_len)) else {
            return true;
        };
        if next_pos > file_len {
            return true;
        }
        if file.seek(SeekFrom::Start(next_pos)).is_err() {
            return true;
        }
        pos = next_pos;
    }
    false
}

fn read_leb128_u32_slice(bytes: &[u8], mut pos: usize) -> Option<(u32, usize)> {
    let mut result = 0u32;
    let mut shift = 0u32;
    for _ in 0..5 {
        let byte = *bytes.get(pos)?;
        pos += 1;
        let low = u32::from(byte & 0x7f);
        if shift == 28 && low > 0x0f {
            return None;
        }
        result |= low << shift;
        if (byte & 0x80) == 0 {
            return Some((result, pos));
        }
        shift += 7;
    }
    None
}

fn read_leb128_u32_reader<R: std::io::Read>(reader: &mut R) -> Option<(u32, u64)> {
    let mut result = 0u32;
    let mut shift = 0u32;
    for i in 1..=5u64 {
        let mut buf = [0u8; 1];
        reader.read_exact(&mut buf).ok()?;
        let byte = buf[0];
        let low = u32::from(byte & 0x7f);
        if shift == 28 && low > 0x0f {
            return None;
        }
        result |= low << shift;
        if (byte & 0x80) == 0 {
            return Some((result, i));
        }
        shift += 7;
    }
    None
}
