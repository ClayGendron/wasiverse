#![forbid(unsafe_code)]
//! WASI preview1 command-line argument and environment variable syscalls.

use super::WASI_MODULE;
use super::mem::{get_memory, write_string_table, write_u32};
use crate::fs::WasiHostAccess;
use crate::types::Errno;
use wasmtime::{Caller, Linker, Result as WasmtimeResult};

pub(crate) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap(
        WASI_MODULE,
        "args_sizes_get",
        |mut caller: Caller<'_, T>, argc_ptr: i32, argv_buf_size_ptr: i32| {
            handle_args_sizes_get(&mut caller, argc_ptr as u32, argv_buf_size_ptr as u32)
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "args_get",
        |mut caller: Caller<'_, T>, argv: i32, argv_buf: i32| {
            handle_args_get(&mut caller, argv as u32, argv_buf as u32)
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "environ_sizes_get",
        |mut caller: Caller<'_, T>, environc_ptr: i32, environ_buf_size_ptr: i32| {
            handle_environ_sizes_get(
                &mut caller,
                environc_ptr as u32,
                environ_buf_size_ptr as u32,
            )
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "environ_get",
        |mut caller: Caller<'_, T>, environ: i32, environ_buf: i32| {
            handle_environ_get(&mut caller, environ as u32, environ_buf as u32)
        },
    )?;
    Ok(())
}

fn handle_args_sizes_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    argc_ptr: u32,
    argv_buf_size_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (argc, buf_size) = {
        let args = caller.data().wasi().args();
        let count = args.len() as u32;
        let bytes: usize = args.iter().map(|a| a.len() + 1).sum();
        (count, bytes as u32)
    };
    or_errno!(write_u32(caller, mem, argc_ptr, argc, "argc")?);
    or_errno!(write_u32(
        caller,
        mem,
        argv_buf_size_ptr,
        buf_size,
        "argv_buf_size"
    )?);
    Ok(Errno::Success.as_i32())
}

fn handle_args_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    argv: u32,
    argv_buf: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let entries: Vec<Vec<u8>> = caller
        .data()
        .wasi()
        .args()
        .iter()
        .map(|a| {
            let mut v = a.as_bytes().to_vec();
            v.push(0);
            v
        })
        .collect();
    write_string_table(caller, mem, argv, argv_buf, &entries)
}

fn handle_environ_sizes_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    environc_ptr: u32,
    environ_buf_size_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let (count, buf_size) = {
        let env = caller.data().wasi().env();
        let count = env.len() as u32;
        let bytes: usize = env.iter().map(|(k, v)| k.len() + 1 + v.len() + 1).sum();
        (count, bytes as u32)
    };
    or_errno!(write_u32(caller, mem, environc_ptr, count, "environc")?);
    or_errno!(write_u32(
        caller,
        mem,
        environ_buf_size_ptr,
        buf_size,
        "environ_buf_size",
    )?);
    Ok(Errno::Success.as_i32())
}

fn handle_environ_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    environ: u32,
    environ_buf: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let entries: Vec<Vec<u8>> = caller
        .data()
        .wasi()
        .env()
        .iter()
        .map(|(k, v)| {
            let mut out = Vec::with_capacity(k.len() + 1 + v.len() + 1);
            out.extend_from_slice(k.as_bytes());
            out.push(b'=');
            out.extend_from_slice(v.as_bytes());
            out.push(0);
            out
        })
        .collect();
    write_string_table(caller, mem, environ, environ_buf, &entries)
}
