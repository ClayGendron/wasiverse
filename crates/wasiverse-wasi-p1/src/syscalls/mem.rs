#![forbid(unsafe_code)]
//! Guest linear-memory ABI helpers for WASI preview1 structs, iovecs, paths, and bitflags.

use crate::fs::{FdFlags, OpenFlags, TimeSpec, WasiHostAccess};
use crate::types::{
    Errno, FileStat, FileType, MAX_IOVECS, MAX_PATH_BYTES, WasiExit, fdflags, fstflags, oflags,
};
use std::ops::Range;
use wasmtime::{Caller, Error as WasmtimeError, Extern, Memory, Result as WasmtimeResult};

pub(crate) fn get_memory<T: WasiHostAccess>(caller: &mut Caller<'_, T>) -> WasmtimeResult<Memory> {
    caller
        .get_export("memory")
        .and_then(Extern::into_memory)
        .ok_or_else(|| {
            WasmtimeError::new(WasiExit::AbiViolation(
                "the program does not export its memory".to_string(),
            ))
        })
}

pub(crate) fn check_align(ptr: u32, align: u32, what: &str) -> WasmtimeResult<()> {
    if align > 1 && !ptr.is_multiple_of(align) {
        return Err(WasmtimeError::new(WasiExit::AbiViolation(format!(
            "{what} pointer {ptr:#x} is not {align}-byte aligned"
        ))));
    }
    Ok(())
}

pub(crate) fn check_bounds(mem_len: usize, ptr: u32, len: usize) -> Result<Range<usize>, Errno> {
    let start = u64::from(ptr);
    let end = start.checked_add(len as u64).ok_or(Errno::Fault)?;
    if end > mem_len as u64 {
        return Err(Errno::Fault);
    }
    Ok(start as usize..end as usize)
}

pub(crate) fn read_guest_bytes<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    len: usize,
) -> Result<Vec<u8>, Errno> {
    let data = mem.data(caller);
    let range = check_bounds(data.len(), ptr, len)?;
    Ok(data[range].to_vec())
}

pub(crate) fn write_guest_bytes<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    bytes: &[u8],
) -> Result<(), Errno> {
    let data = mem.data_mut(caller);
    let range = check_bounds(data.len(), ptr, bytes.len())?;
    data[range].copy_from_slice(bytes);
    Ok(())
}

pub(crate) fn write_u32<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    val: u32,
    what: &str,
) -> WasmtimeResult<Result<(), Errno>> {
    check_align(ptr, 4, what)?;
    Ok(write_guest_bytes(caller, mem, ptr, &val.to_le_bytes()))
}

pub(crate) fn write_u64<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    val: u64,
    what: &str,
) -> WasmtimeResult<Result<(), Errno>> {
    check_align(ptr, 8, what)?;
    Ok(write_guest_bytes(caller, mem, ptr, &val.to_le_bytes()))
}

pub(crate) fn read_iovecs<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    mem: Memory,
    iovs_ptr: u32,
    iovs_len: u32,
) -> WasmtimeResult<Result<Vec<(u32, usize)>, Errno>> {
    let count = iovs_len as usize;
    if count > MAX_IOVECS {
        return Ok(Err(Errno::Inval));
    }
    if count == 0 {
        return Ok(Ok(Vec::new()));
    }
    check_align(iovs_ptr, 4, "iovs")?;
    let data = mem.data(caller);
    let Some(table_bytes) = count.checked_mul(8) else {
        return Ok(Err(Errno::Fault));
    };
    let range = match check_bounds(data.len(), iovs_ptr, table_bytes) {
        Ok(r) => r,
        Err(e) => return Ok(Err(e)),
    };
    let slice = &data[range];
    let mut out = Vec::with_capacity(count);
    for i in 0..count {
        let base = i * 8;
        let buf_ptr = u32::from_le_bytes(slice[base..base + 4].try_into().unwrap());
        let buf_len = u32::from_le_bytes(slice[base + 4..base + 8].try_into().unwrap()) as usize;
        if check_bounds(data.len(), buf_ptr, buf_len).is_err() {
            return Ok(Err(Errno::Fault));
        }
        out.push((buf_ptr, buf_len));
    }
    Ok(Ok(out))
}

/// Copy bytes out of validated guest iovecs, passing over the first `skip` bytes they name and
/// taking no more than `max_bytes`.
pub(crate) fn gather_from_iovecs<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    mem: Memory,
    iovecs: &[(u32, usize)],
    skip: usize,
    max_bytes: usize,
) -> Vec<u8> {
    let total = iovecs
        .iter()
        .fold(0usize, |acc, &(_, len)| acc.saturating_add(len))
        .saturating_sub(skip)
        .min(max_bytes);
    let mut out = Vec::with_capacity(total);
    let data = mem.data(caller);
    let mut to_skip = skip;
    let mut remaining = total;
    for &(ptr, len) in iovecs {
        if remaining == 0 {
            break;
        }
        let passed = len.min(to_skip);
        to_skip -= passed;
        let take = (len - passed).min(remaining);
        if take == 0 {
            continue;
        }
        let start = ptr as usize + passed;
        out.extend_from_slice(&data[start..start + take]);
        remaining -= take;
    }
    out
}

/// Copy bytes into validated guest iovecs, passing over the first `skip` bytes they name. The
/// count is how many bytes found room.
pub(crate) fn scatter_to_iovecs<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    iovecs: &[(u32, usize)],
    skip: usize,
    src: &[u8],
) -> usize {
    let data = mem.data_mut(caller);
    let mut to_skip = skip;
    let mut pos = 0usize;
    for &(ptr, len) in iovecs {
        if pos >= src.len() {
            break;
        }
        let passed = len.min(to_skip);
        to_skip -= passed;
        let take = (len - passed).min(src.len() - pos);
        if take == 0 {
            continue;
        }
        let start = ptr as usize + passed;
        data[start..start + take].copy_from_slice(&src[pos..pos + take]);
        pos += take;
    }
    pos
}

pub(crate) fn write_fdstat<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    filetype: FileType,
    flags: FdFlags,
    rights_base: u64,
    rights_inheriting: u64,
) -> WasmtimeResult<Result<(), Errno>> {
    check_align(ptr, 8, "fdstat")?;
    let mut buf = [0u8; 24];
    buf[0] = filetype.as_u8();
    buf[2..4].copy_from_slice(&fd_flags_to_bits(flags).to_le_bytes());
    buf[8..16].copy_from_slice(&rights_base.to_le_bytes());
    buf[16..24].copy_from_slice(&rights_inheriting.to_le_bytes());
    Ok(write_guest_bytes(caller, mem, ptr, &buf))
}

pub(crate) fn write_filestat<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    stat: &FileStat,
) -> WasmtimeResult<Result<(), Errno>> {
    check_align(ptr, 8, "filestat")?;
    let mut buf = [0u8; 64];
    buf[0..8].copy_from_slice(&stat.dev.to_le_bytes());
    buf[8..16].copy_from_slice(&stat.ino.to_le_bytes());
    buf[16] = stat.file_type.as_u8();
    buf[24..32].copy_from_slice(&stat.nlink.to_le_bytes());
    buf[32..40].copy_from_slice(&stat.size.to_le_bytes());
    buf[40..48].copy_from_slice(&stat.atim_ns.to_le_bytes());
    buf[48..56].copy_from_slice(&stat.mtim_ns.to_le_bytes());
    buf[56..64].copy_from_slice(&stat.ctim_ns.to_le_bytes());
    Ok(write_guest_bytes(caller, mem, ptr, &buf))
}

pub(crate) fn encode_dirent(d_next: u64, d_ino: u64, d_type: FileType, name: &str) -> Vec<u8> {
    let name_bytes = name.as_bytes();
    let mut buf = Vec::with_capacity(24 + name_bytes.len());
    buf.extend_from_slice(&d_next.to_le_bytes());
    buf.extend_from_slice(&d_ino.to_le_bytes());
    buf.extend_from_slice(&(name_bytes.len() as u32).to_le_bytes());
    buf.push(d_type.as_u8());
    buf.extend_from_slice(&[0u8; 3]);
    buf.extend_from_slice(name_bytes);
    buf
}

pub(crate) fn fd_flags_from_bits(bits: u16) -> Result<FdFlags, Errno> {
    if (bits & !fdflags::ALL) != 0 {
        return Err(Errno::Inval);
    }
    Ok(FdFlags {
        append: (bits & fdflags::APPEND) != 0,
        dsync: (bits & fdflags::DSYNC) != 0,
        nonblock: (bits & fdflags::NONBLOCK) != 0,
        rsync: (bits & fdflags::RSYNC) != 0,
        sync: (bits & fdflags::SYNC) != 0,
    })
}

pub(crate) fn fd_flags_to_bits(flags: FdFlags) -> u16 {
    let mut bits = 0u16;
    if flags.append {
        bits |= fdflags::APPEND;
    }
    if flags.dsync {
        bits |= fdflags::DSYNC;
    }
    if flags.nonblock {
        bits |= fdflags::NONBLOCK;
    }
    if flags.rsync {
        bits |= fdflags::RSYNC;
    }
    if flags.sync {
        bits |= fdflags::SYNC;
    }
    bits
}

pub(crate) fn open_flags_from_bits(bits: u16) -> Result<OpenFlags, Errno> {
    if (bits & !oflags::ALL) != 0 {
        return Err(Errno::Inval);
    }
    Ok(OpenFlags {
        create: (bits & oflags::CREAT) != 0,
        directory: (bits & oflags::DIRECTORY) != 0,
        exclusive: (bits & oflags::EXCL) != 0,
        truncate: (bits & oflags::TRUNC) != 0,
    })
}

pub(crate) fn parse_time_specs(
    atim: u64,
    mtim: u64,
    flags: u16,
) -> Result<(TimeSpec, TimeSpec), Errno> {
    if (flags & !fstflags::ALL) != 0 {
        return Err(Errno::Inval);
    }
    let atim_set = (flags & fstflags::ATIM) != 0;
    let atim_now = (flags & fstflags::ATIM_NOW) != 0;
    let mtim_set = (flags & fstflags::MTIM) != 0;
    let mtim_now = (flags & fstflags::MTIM_NOW) != 0;
    if (atim_set && atim_now) || (mtim_set && mtim_now) {
        return Err(Errno::Inval);
    }
    let a = if atim_now {
        TimeSpec::Now
    } else if atim_set {
        TimeSpec::TimestampNs(atim)
    } else {
        TimeSpec::Omit
    };
    let m = if mtim_now {
        TimeSpec::Now
    } else if mtim_set {
        TimeSpec::TimestampNs(mtim)
    } else {
        TimeSpec::Omit
    };
    Ok((a, m))
}

pub(crate) fn read_raw_path<T: WasiHostAccess>(
    caller: &Caller<'_, T>,
    mem: Memory,
    ptr: u32,
    len: u32,
) -> Result<Vec<u8>, Errno> {
    let len_usize = len as usize;
    if len_usize > MAX_PATH_BYTES {
        return Err(Errno::NameTooLong);
    }
    read_guest_bytes(caller, mem, ptr, len_usize)
}

pub(crate) fn write_string_table<T: WasiHostAccess>(
    caller: &mut Caller<'_, T>,
    mem: Memory,
    ptrs_ptr: u32,
    buf_ptr: u32,
    entries: &[Vec<u8>],
) -> WasmtimeResult<i32> {
    if entries.is_empty() {
        return Ok(Errno::Success.as_i32());
    }
    check_align(ptrs_ptr, 4, "string table")?;
    let total_bytes: usize = entries.iter().map(Vec::len).sum();
    let ptrs_bytes = entries.len().saturating_mul(4);
    let mem_len = mem.data(&*caller).len();
    let ptr_range = match check_bounds(mem_len, ptrs_ptr, ptrs_bytes) {
        Ok(r) => r,
        Err(e) => return Ok(e.as_i32()),
    };
    let buf_range = match check_bounds(mem_len, buf_ptr, total_bytes) {
        Ok(r) => r,
        Err(e) => return Ok(e.as_i32()),
    };

    let mut ptr_table = Vec::with_capacity(ptrs_bytes);
    let mut flat_buf = Vec::with_capacity(total_bytes);
    let mut cur = buf_ptr;
    for item in entries {
        ptr_table.extend_from_slice(&cur.to_le_bytes());
        flat_buf.extend_from_slice(item);
        cur = cur.wrapping_add(item.len() as u32);
    }
    let data = mem.data_mut(caller);
    data[ptr_range].copy_from_slice(&ptr_table);
    data[buf_range].copy_from_slice(&flat_buf);
    Ok(Errno::Success.as_i32())
}
