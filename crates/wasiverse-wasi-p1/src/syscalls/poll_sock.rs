#![forbid(unsafe_code)]
//! WASI preview1 poll, process exit/raise, scheduler yield, and socket stub syscalls.

use super::clock_rand::peek_clock_ns;
use super::mem::{
    check_align, check_bounds, get_memory, read_guest_bytes, write_guest_bytes, write_u32,
};
use super::{WASI_MODULE, yield_to_host};
use crate::fs::{WasiHostAccess, WasiHostRequest};
use crate::state::{FdEntry, WasiState};
use crate::types::{Errno, MAX_SUBSCRIPTIONS, WasiExit, clockid, eventtype, rights, subclockflags};
use wasmtime::{Caller, Error as WasmtimeError, Linker, Result as WasmtimeResult};

const EVENTRWFLAGS_FD_READWRITE_HANGUP: u16 = 1;

enum ParsedSub {
    Clock {
        userdata: u64,
        clock_id: u32,
        timeout: u64,
        precision: u64,
        abstime: bool,
    },
    FdRead {
        userdata: u64,
        fd: u32,
    },
    FdWrite {
        userdata: u64,
        fd: u32,
    },
}

struct PollEvent {
    userdata: u64,
    error: Errno,
    ev_type: u8,
    nbytes: u64,
    flags: u16,
}

pub(crate) fn register<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap_async(
        WASI_MODULE,
        "poll_oneoff",
        |mut caller: Caller<'_, T>,
         (in_ptr, out_ptr, nsubscriptions, nevents_ptr): (i32, i32, i32, i32)| {
            Box::new(async move {
                handle_poll_oneoff(
                    &mut caller,
                    in_ptr as u32,
                    out_ptr as u32,
                    nsubscriptions as u32 as usize,
                    nevents_ptr as u32,
                )
                .await
            })
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "proc_exit",
        |_caller: Caller<'_, T>, rval: i32| -> WasmtimeResult<()> {
            Err(WasmtimeError::new(WasiExit::ProcExit((rval & 0xff) as u8)))
        },
    )?;
    linker.func_wrap(WASI_MODULE, "proc_raise", |_sig: i32| -> i32 {
        Errno::NotSup.as_i32()
    })?;
    linker.func_wrap(WASI_MODULE, "sched_yield", || -> i32 {
        Errno::Success.as_i32()
    })?;
    register_sock_stubs(linker)
}

fn register_sock_stubs<T: WasiHostAccess + 'static>(linker: &mut Linker<T>) -> WasmtimeResult<()> {
    linker.func_wrap(
        WASI_MODULE,
        "sock_accept",
        |caller: Caller<'_, T>, fd: i32, _flags: i32, _fd_ptr: i32| -> i32 {
            sock_stub_errno(caller.data().wasi(), fd as u32).as_i32()
        },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "sock_recv",
        |caller: Caller<'_, T>,
         fd: i32,
         _ri_data: i32,
         _ri_data_len: i32,
         _ri_flags: i32,
         _ro_datalen: i32,
         _ro_flags: i32|
         -> i32 { sock_stub_errno(caller.data().wasi(), fd as u32).as_i32() },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "sock_send",
        |caller: Caller<'_, T>,
         fd: i32,
         _si_data: i32,
         _si_data_len: i32,
         _si_flags: i32,
         _so_datalen: i32|
         -> i32 { sock_stub_errno(caller.data().wasi(), fd as u32).as_i32() },
    )?;
    linker.func_wrap(
        WASI_MODULE,
        "sock_shutdown",
        |caller: Caller<'_, T>, fd: i32, _how: i32| -> i32 {
            sock_stub_errno(caller.data().wasi(), fd as u32).as_i32()
        },
    )?;
    Ok(())
}

async fn handle_poll_oneoff<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    in_ptr: u32,
    out_ptr: u32,
    count: usize,
    nevents_ptr: u32,
) -> WasmtimeResult<i32> {
    let mem = get_memory(caller)?;
    if count == 0 {
        return Ok(Errno::Inval.as_i32());
    }
    if count > MAX_SUBSCRIPTIONS {
        return Ok(Errno::NoMem.as_i32());
    }
    check_align(in_ptr, 8, "poll_oneoff in")?;
    check_align(out_ptr, 8, "poll_oneoff out")?;
    check_align(nevents_ptr, 4, "nevents")?;

    let in_bytes = or_errno!(read_guest_bytes(caller, mem, in_ptr, count * 48));
    if check_bounds(mem.data(&*caller).len(), out_ptr, count * 32).is_err() {
        return Ok(Errno::Fault.as_i32());
    }
    let subs = or_errno!(parse_subscriptions(&in_bytes, count));

    let mut events = collect_fd_events(caller.data().wasi(), &subs);
    if events.is_empty() {
        match poll_clock_events(caller, &subs).await? {
            Ok(clock_events) => events = clock_events,
            Err(e) => return Ok(e.as_i32()),
        }
    }

    let out_bytes = encode_poll_events(&events);
    or_errno!(write_guest_bytes(caller, mem, out_ptr, &out_bytes));
    or_errno!(write_u32(
        caller,
        mem,
        nevents_ptr,
        events.len() as u32,
        "nevents"
    )?);
    Ok(Errno::Success.as_i32())
}

fn parse_subscriptions(in_bytes: &[u8], count: usize) -> Result<Vec<ParsedSub>, Errno> {
    let mut subs = Vec::with_capacity(count);
    for i in 0..count {
        let s = &in_bytes[i * 48..(i + 1) * 48];
        let userdata = u64::from_le_bytes(s[0..8].try_into().unwrap());
        match s[8] {
            eventtype::CLOCK => {
                let cid = u32::from_le_bytes(s[16..20].try_into().unwrap());
                if !matches!(
                    cid,
                    clockid::REALTIME
                        | clockid::MONOTONIC
                        | clockid::PROCESS_CPUTIME_ID
                        | clockid::THREAD_CPUTIME_ID
                ) {
                    return Err(Errno::Inval);
                }
                let timeout = u64::from_le_bytes(s[24..32].try_into().unwrap());
                let precision = u64::from_le_bytes(s[32..40].try_into().unwrap());
                let flags = u16::from_le_bytes(s[40..42].try_into().unwrap());
                if (flags & !subclockflags::ABSTIME) != 0 {
                    return Err(Errno::Inval);
                }
                subs.push(ParsedSub::Clock {
                    userdata,
                    clock_id: cid,
                    timeout,
                    precision,
                    abstime: (flags & subclockflags::ABSTIME) != 0,
                });
            }
            eventtype::FD_READ => {
                let fd = u32::from_le_bytes(s[16..20].try_into().unwrap());
                subs.push(ParsedSub::FdRead { userdata, fd });
            }
            eventtype::FD_WRITE => {
                let fd = u32::from_le_bytes(s[16..20].try_into().unwrap());
                subs.push(ParsedSub::FdWrite { userdata, fd });
            }
            _ => return Err(Errno::Inval),
        }
    }
    Ok(subs)
}

fn collect_fd_events(state: &WasiState, subs: &[ParsedSub]) -> Vec<PollEvent> {
    let mut events = Vec::new();
    for sub in subs {
        match *sub {
            ParsedSub::FdRead { userdata, fd } => {
                events.push(eval_fd_read_sub(state, userdata, fd))
            }
            ParsedSub::FdWrite { userdata, fd } => {
                events.push(eval_fd_write_sub(state, userdata, fd));
            }
            ParsedSub::Clock { .. } => {}
        }
    }
    events
}

async fn poll_clock_events<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    subs: &[ParsedSub],
) -> WasmtimeResult<Result<Vec<PollEvent>, Errno>> {
    let mut clock_waits: Vec<(u64, u64)> = Vec::new();
    for sub in subs {
        if let ParsedSub::Clock {
            userdata,
            clock_id,
            timeout,
            precision,
            abstime,
        } = *sub
        {
            let wait_ns = if abstime {
                let now = match peek_clock_ns(caller, clock_id, precision).await {
                    Ok(t) => t,
                    Err(e) => return Ok(Err(e)),
                };
                timeout.saturating_sub(now)
            } else {
                timeout
            };
            clock_waits.push((userdata, wait_ns));
        }
    }

    let mut events = Vec::new();
    if let Some(min_wait) = clock_waits.iter().map(|&(_, w)| w).min() {
        if min_wait > 0 {
            let handled_virtually = caller
                .data_mut()
                .wasi_mut()
                .determinism_mut()
                .handle_virtual_sleep(min_wait);
            if !handled_virtually {
                let _ = yield_to_host(
                    caller,
                    WasiHostRequest::Sleep {
                        duration_ns: min_wait,
                    },
                )
                .await;
                caller.data().check_interrupted()?;
            }
        }
        for (userdata, wait_ns) in clock_waits {
            if wait_ns == min_wait {
                events.push(PollEvent {
                    userdata,
                    error: Errno::Success,
                    ev_type: eventtype::CLOCK,
                    nbytes: 0,
                    flags: 0,
                });
            }
        }
    }
    Ok(Ok(events))
}

fn encode_poll_events(events: &[PollEvent]) -> Vec<u8> {
    let mut out_bytes = Vec::with_capacity(events.len() * 32);
    for ev in events {
        let mut rec = [0u8; 32];
        rec[0..8].copy_from_slice(&ev.userdata.to_le_bytes());
        rec[8..10].copy_from_slice(&ev.error.as_u16().to_le_bytes());
        rec[10] = ev.ev_type;
        rec[16..24].copy_from_slice(&ev.nbytes.to_le_bytes());
        rec[24..26].copy_from_slice(&ev.flags.to_le_bytes());
        out_bytes.extend_from_slice(&rec);
    }
    out_bytes
}

fn eval_fd_read_sub(state: &WasiState, userdata: u64, fd: u32) -> PollEvent {
    match state.fds.get(&fd) {
        Some(FdEntry::Stdin { .. }) => {
            let rem = state.stdin_remaining() as u64;
            PollEvent {
                userdata,
                error: Errno::Success,
                ev_type: eventtype::FD_READ,
                nbytes: rem,
                flags: if rem == 0 {
                    EVENTRWFLAGS_FD_READWRITE_HANGUP
                } else {
                    0
                },
            }
        }
        Some(FdEntry::File {
            is_dir: false,
            rights_base,
            ..
        }) if (*rights_base & rights::FD_READ) != 0 => PollEvent {
            userdata,
            error: Errno::Success,
            ev_type: eventtype::FD_READ,
            nbytes: 1,
            flags: 0,
        },
        _ => PollEvent {
            userdata,
            error: Errno::Badf,
            ev_type: eventtype::FD_READ,
            nbytes: 0,
            flags: 0,
        },
    }
}

fn eval_fd_write_sub(state: &WasiState, userdata: u64, fd: u32) -> PollEvent {
    match state.fds.get(&fd) {
        Some(FdEntry::Stdout { .. } | FdEntry::Stderr { .. }) => PollEvent {
            userdata,
            error: Errno::Success,
            ev_type: eventtype::FD_WRITE,
            nbytes: 65536,
            flags: 0,
        },
        Some(FdEntry::File {
            is_dir: false,
            rights_base,
            mount_idx,
            ..
        }) if state.mounts[*mount_idx].writable && (*rights_base & rights::FD_WRITE) != 0 => {
            PollEvent {
                userdata,
                error: Errno::Success,
                ev_type: eventtype::FD_WRITE,
                nbytes: 65536,
                flags: 0,
            }
        }
        _ => PollEvent {
            userdata,
            error: Errno::Badf,
            ev_type: eventtype::FD_WRITE,
            nbytes: 0,
            flags: 0,
        },
    }
}

fn sock_stub_errno(state: &WasiState, fd: u32) -> Errno {
    if state.fds.contains_key(&fd) {
        Errno::NotSup
    } else {
        Errno::Badf
    }
}
