#![forbid(unsafe_code)]
//! WASI preview1 clock and randomness syscalls with bounded chunked random fills.

use super::mem::{check_align, check_bounds, get_memory, write_guest_bytes, write_u64};
use super::{WASI_MODULE, yield_to_host};
use crate::determinism::RandomMode;
use crate::fs::{WasiHostAccess, WasiHostReply, WasiHostRequest};
use crate::types::{Errno, PREAD_CHUNK_BYTES, clockid};
use wasmtime::{Caller, Linker, Memory, Result as WasmtimeResult};

pub(crate) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap(
        WASI_MODULE,
        "clock_res_get",
        |mut caller: Caller<'_, T>, clock_id: i32, res_ptr: i32| {
            handle_clock_res_get(&mut caller, clock_id as u32, res_ptr as u32)
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "clock_time_get",
        |mut caller: Caller<'_, T>, (clock_id, precision, time_ptr): (i32, i64, i32)| {
            Box::new(async move {
                handle_clock_time_get(
                    &mut caller,
                    clock_id as u32,
                    precision as u64,
                    time_ptr as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap_async(
        WASI_MODULE,
        "random_get",
        |mut caller: Caller<'_, T>, (buf_ptr, buf_len): (i32, i32)| {
            Box::new(async move {
                handle_random_get(&mut caller, buf_ptr as u32, buf_len as u32 as usize).await
            })
        },
    )?;
    Ok(())
}

fn handle_clock_res_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    clock_id: u32,
    res_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let res_ns = match clock_id {
        clockid::REALTIME
        | clockid::MONOTONIC
        | clockid::PROCESS_CPUTIME_ID
        | clockid::THREAD_CPUTIME_ID => 1_000u64,
        _ => return Ok(Errno::Inval.as_i32()),
    };
    or_errno!(write_u64(caller, mem, res_ptr, res_ns, "resolution")?);
    Ok(Errno::Success.as_i32())
}

async fn handle_clock_time_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    clock_id: u32,
    precision: u64,
    time_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    check_align(time_ptr, 8, "timestamp")?;
    let now_opt = match clock_id {
        clockid::REALTIME => caller
            .data_mut()
            .wasi_mut()
            .determinism_mut()
            .try_realtime_ns(),
        clockid::MONOTONIC | clockid::PROCESS_CPUTIME_ID | clockid::THREAD_CPUTIME_ID => caller
            .data_mut()
            .wasi_mut()
            .determinism_mut()
            .try_monotonic_ns(),
        _ => return Ok(Errno::Inval.as_i32()),
    };
    let now = match now_opt {
        Some(ns) => ns,
        None => {
            let reply = yield_to_host(
                caller,
                WasiHostRequest::ClockTimeGet {
                    clock_id,
                    precision,
                },
            )
            .await;
            caller.data().check_interrupted()?;
            match reply {
                WasiHostReply::ClockTime(Ok(ns)) => ns,
                WasiHostReply::ClockTime(Err(e)) => return Ok(e.as_i32()),
                _ => return Ok(Errno::Io.as_i32()),
            }
        }
    };
    or_errno!(write_u64(caller, mem, time_ptr, now, "timestamp")?);
    Ok(Errno::Success.as_i32())
}

async fn handle_random_get<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    ptr: u32,
    len: usize,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    let range = or_errno!(check_bounds(mem.data(&*caller).len(), ptr, len));
    if len == 0 {
        return Ok(Errno::Success.as_i32());
    }
    let yield_host_mode = matches!(
        caller.data().wasi().determinism().config().random,
        RandomMode::YieldToHost
    );
    let res = if yield_host_mode {
        fill_random_via_host(caller, mem, ptr, len).await?
    } else {
        fill_random_local(caller, mem, range.start, len)
    };
    match res {
        Ok(()) => Ok(Errno::Success.as_i32()),
        Err(e) => Ok(e.as_i32()),
    }
}

fn fill_random_local<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    start: usize,
    total_len: usize,
) -> Result<(), Errno> {
    let mut chunk = vec![0u8; total_len.min(PREAD_CHUNK_BYTES)];
    let mut written = 0usize;
    while written < total_len {
        let take = (total_len - written).min(chunk.len());
        let slice = &mut chunk[..take];
        if !caller
            .data_mut()
            .wasi_mut()
            .determinism_mut()
            .try_fill_random(slice)
        {
            return Err(Errno::Io);
        }
        let dst = start + written;
        mem.data_mut(&mut *caller)[dst..dst + take].copy_from_slice(slice);
        written += take;
    }
    Ok(())
}

async fn fill_random_via_host<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    total_len: usize,
) -> WasmtimeResult<Result<(), Errno>> {
    let mut written = 0usize;
    while written < total_len {
        let take = (total_len - written).min(PREAD_CHUNK_BYTES);
        let reply = yield_to_host(caller, WasiHostRequest::RandomGet { len: take }).await;
        caller.data().check_interrupted()?;
        let bytes = match reply {
            WasiHostReply::RandomBytes(Ok(b)) if b.len() == take => b,
            WasiHostReply::RandomBytes(Err(e)) => return Ok(Err(e)),
            _ => return Ok(Err(Errno::Io)),
        };
        if let Err(e) = write_guest_bytes(caller, mem, ptr + written as u32, &bytes) {
            return Ok(Err(e));
        }
        written += take;
    }
    Ok(Ok(()))
}

pub(crate) async fn peek_clock_ns<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    clock_id: u32,
    precision: u64,
) -> Result<u64, Errno> {
    let local = match clock_id {
        clockid::REALTIME => caller.data().wasi().determinism().peek_realtime_ns(),
        _ => caller.data().wasi().determinism().peek_monotonic_ns(),
    };
    if let Some(ns) = local {
        return Ok(ns);
    }
    match yield_to_host(
        caller,
        WasiHostRequest::ClockTimeGet {
            clock_id,
            precision,
        },
    )
    .await
    {
        WasiHostReply::ClockTime(res) => res,
        _ => Err(Errno::Io),
    }
}
