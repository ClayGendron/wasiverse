#![deny(unsafe_code)]
//! Conversions between Python objects and the front door's types: a file request as the dict a
//! Python mount reads, the dict it answers with as a reply, and a run's record of its files.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};
use wasiverse::{
    AccessMode, DirEntry, DirPage, Errno, FileRecord, FileStat, FileType, FsError, FsReply,
    FsRequest, OpenedHandle, SnapshotOrigin, TimeSpec, WriteTarget,
};

/// A file operation under a mount Python serves, as the dict its mount reads.
pub fn host_request_to_py(py: Python<'_>, req: FsRequest) -> PyResult<Py<PyAny>> {
    let d = PyDict::new(py);
    d.set_item("kind", "fs")?;
    populate_fs_request(py, &d, req)?;
    Ok(d.into_any().unbind())
}

fn populate_fs_request(py: Python<'_>, d: &Bound<'_, PyDict>, req: FsRequest) -> PyResult<()> {
    d.set_item("op", req.method_name())?;
    match req {
        FsRequest::Open {
            mount_id,
            path,
            folder_only,
            follow_symlinks,
            open_flags,
            access,
            fd_flags,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("path", path)?;
            d.set_item("folder_only", folder_only)?;
            d.set_item("follow_symlinks", follow_symlinks)?;
            d.set_item("create", open_flags.create)?;
            d.set_item("exclusive", open_flags.exclusive)?;
            d.set_item("truncate", open_flags.truncate)?;
            d.set_item(
                "access",
                match access {
                    AccessMode::ReadOnly => "ro",
                    AccessMode::WriteOnly => "wo",
                    AccessMode::ReadWrite => "rw",
                    _ => return Err(unknown_request("access mode")),
                },
            )?;
            d.set_item("append", fd_flags.append)?;
        }
        FsRequest::ReadAt { .. }
        | FsRequest::Write { .. }
        | FsRequest::SetSize { .. }
        | FsRequest::SetFlags { .. } => populate_fs_handle_io_request(py, d, req)?,
        FsRequest::StatHandle { .. }
        | FsRequest::Sync { .. }
        | FsRequest::Close { .. }
        | FsRequest::ReaddirPage { .. } => populate_fs_handle_meta_request(d, req)?,
        other => populate_fs_path_request(d, other)?,
    }
    Ok(())
}

fn populate_fs_handle_io_request(
    py: Python<'_>,
    d: &Bound<'_, PyDict>,
    req: FsRequest,
) -> PyResult<()> {
    match req {
        FsRequest::ReadAt {
            mount_id,
            handle,
            offset,
            max_bytes,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
            d.set_item("offset", offset)?;
            d.set_item("max_bytes", max_bytes)?;
        }
        FsRequest::Write {
            mount_id,
            handle,
            target,
            data,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
            match target {
                WriteTarget::At(off) => {
                    d.set_item("append", false)?;
                    d.set_item("offset", off)?;
                }
                WriteTarget::Append => {
                    d.set_item("append", true)?;
                    d.set_item("offset", py.None())?;
                }
                _ => return Err(unknown_request("write target")),
            }
            d.set_item("data", PyBytes::new(py, &data))?;
        }
        FsRequest::SetSize {
            mount_id,
            handle,
            size,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
            d.set_item("size", size)?;
        }
        FsRequest::SetFlags {
            mount_id,
            handle,
            fd_flags,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
            d.set_item("append", fd_flags.append)?;
            d.set_item("nonblock", fd_flags.nonblock)?;
        }
        _ => {}
    }
    Ok(())
}

fn populate_fs_handle_meta_request(d: &Bound<'_, PyDict>, req: FsRequest) -> PyResult<()> {
    match req {
        FsRequest::StatHandle {
            mount_id, handle, ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
        }
        FsRequest::Sync {
            mount_id,
            handle,
            data_only,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
            d.set_item("data_only", data_only)?;
        }
        FsRequest::Close {
            mount_id,
            handle,
            commit,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
            d.set_item("commit", commit)?;
        }
        FsRequest::ReaddirPage {
            mount_id,
            handle,
            cursor,
            max_entries,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("handle", handle)?;
            d.set_item("cursor", cursor)?;
            d.set_item("max_entries", max_entries)?;
        }
        _ => {}
    }
    Ok(())
}

fn populate_fs_path_request(d: &Bound<'_, PyDict>, req: FsRequest) -> PyResult<()> {
    match req {
        FsRequest::StatPath {
            mount_id,
            path,
            follow_symlinks,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("path", path)?;
            d.set_item("follow_symlinks", follow_symlinks)?;
        }
        FsRequest::Mkdir { mount_id, path, .. }
        | FsRequest::Remove { mount_id, path, .. }
        | FsRequest::Rmdir { mount_id, path, .. }
        | FsRequest::Readlink { mount_id, path, .. } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("path", path)?;
        }
        FsRequest::Rename {
            mount_id,
            old_path,
            new_path,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("old_path", old_path)?;
            d.set_item("new_path", new_path)?;
        }
        FsRequest::SetTimes {
            mount_id,
            path,
            handle,
            follow_symlinks,
            atim,
            mtim,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("path", path)?;
            d.set_item("handle", handle)?;
            d.set_item("follow_symlinks", follow_symlinks)?;
            d.set_item("atim", timespec_to_tuple(atim)?)?;
            d.set_item("mtim", timespec_to_tuple(mtim)?)?;
        }
        FsRequest::Symlink {
            mount_id,
            target,
            link_path,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("target", target)?;
            d.set_item("link_path", link_path)?;
        }
        FsRequest::Link {
            mount_id,
            old_path,
            new_path,
            follow_symlinks,
            ..
        } => {
            d.set_item("mount_id", mount_id)?;
            d.set_item("old_path", old_path)?;
            d.set_item("new_path", new_path)?;
            d.set_item("follow_symlinks", follow_symlinks)?;
        }
        _ => {}
    }
    Ok(())
}

fn timespec_to_tuple(ts: TimeSpec) -> PyResult<(&'static str, Option<u64>)> {
    Ok(match ts {
        TimeSpec::Omit => ("omit", None),
        TimeSpec::Now => ("now", None),
        TimeSpec::TimestampNs(ns) => ("ns", Some(ns)),
        _ => return Err(unknown_request("time")),
    })
}

/// The refusal of a part of a file request this binding does not know yet. Python's provider is
/// not called. During a run or a turn the `ValueError` is raised out of `run()`. Only while a
/// session opens or closes is the program answered instead, with an I/O error.
fn unknown_request(part: &str) -> PyErr {
    PyValueError::new_err(format!(
        "a file request's {part} this binding does not know"
    ))
}

pub(crate) fn parse_fs_reply(d: &Bound<'_, PyDict>) -> PyResult<Result<FsReply, FsError>> {
    if let Some(err_no) = get_opt::<u16>(d, "errno")? {
        let errno = Errno::from_u16(err_no).unwrap_or(Errno::Io);
        let is_fault: bool = get_opt(d, "is_fault")?.unwrap_or(false);
        let message: String = get_opt(d, "message")?.unwrap_or_else(|| format!("{errno:?}"));
        let mut error = FsError::errno(errno);
        error.message = message;
        error.is_fault = is_fault;
        return Ok(Err(error));
    }
    let reply_kind: String = get_opt(d, "reply")?.unwrap_or_else(|| "unit".to_string());
    let rep = match reply_kind.as_str() {
        "unit" => FsReply::Unit,
        "bytes" => FsReply::Bytes(get_opt(d, "data")?.unwrap_or_default()),
        "written" => FsReply::Written(req_val(d, "written")?),
        "link_target" => FsReply::LinkTarget(req_str(d, "target")?),
        "stat" => {
            let st_obj = d
                .get_item("stat")?
                .ok_or_else(|| PyValueError::new_err("missing 'stat' in fs reply"))?;
            FsReply::Stat(parse_file_stat(st_obj.cast::<PyDict>()?)?)
        }
        "opened" => {
            let handle: u64 = req_val(d, "handle")?;
            let st_obj = d
                .get_item("stat")?
                .ok_or_else(|| PyValueError::new_err("missing 'stat' in opened fs reply"))?;
            let stat = parse_file_stat(st_obj.cast::<PyDict>()?)?;
            FsReply::Opened(OpenedHandle::new(handle, stat))
        }
        "dir_page" => {
            let raw_entries = d
                .get_item("entries")?
                .ok_or_else(|| PyValueError::new_err("missing 'entries' in dir_page"))?;
            let mut entries = Vec::new();
            for item in raw_entries.try_iter()? {
                let item = item?;
                let (name, kind, ino): (String, String, u64) = item.extract()?;
                entries.push(DirEntry::new(name, str_to_file_type(&kind), ino));
            }
            let next_cursor: Option<String> = get_opt(d, "next_cursor")?;
            FsReply::DirPage(DirPage::new(entries, next_cursor))
        }
        other => {
            return Err(PyValueError::new_err(format!(
                "unknown fs reply variant '{other}'"
            )));
        }
    };
    Ok(Ok(rep))
}

fn parse_file_stat(d: &Bound<'_, PyDict>) -> PyResult<FileStat> {
    let kind: String = req_str(d, "kind")?;
    let size: u64 = get_opt(d, "size")?.unwrap_or(0);
    let mtim_ns: u64 = get_opt(d, "mtime_ns")?.unwrap_or(0);
    let ino: u64 = get_opt(d, "ino")?.unwrap_or(1);
    let dev: u64 = get_opt(d, "dev")?.unwrap_or(1);
    let mut stat = FileStat::new(str_to_file_type(&kind), ino, size, mtim_ns);
    stat.dev = dev;
    Ok(stat)
}

fn str_to_file_type(s: &str) -> FileType {
    match s {
        "dir" => FileType::Directory,
        "symlink" => FileType::SymbolicLink,
        _ => FileType::RegularFile,
    }
}

pub fn file_record_to_py(py: Python<'_>, rec: FileRecord) -> PyResult<Py<PyAny>> {
    let d = PyDict::new(py);
    let calls = PyDict::new(py);
    for (k, v) in rec.calls {
        calls.set_item(k, v)?;
    }
    let faults = PyList::empty(py);
    for f in rec.faults {
        faults.append((f.method, f.path, f.error))?;
    }
    let refused = PyList::empty(py);
    for r in rec.refused {
        let (at, cause) = (r.at.as_str(), r.cause.as_str());
        refused.append((r.mount, r.method, r.paths, r.errno.as_u16(), at, cause))?;
    }
    d.set_item("calls", calls)?;
    d.set_item("faults", faults)?;
    d.set_item("refused", refused)?;
    d.set_item("refused_total", rec.refused_total)?;
    Ok(d.into_any().unbind())
}

pub fn origin_to_py(py: Python<'_>, o: &SnapshotOrigin) -> PyResult<Py<PyAny>> {
    let d = PyDict::new(py);
    d.set_item("program", &o.program)?;
    d.set_item("code", &o.code)?;
    d.set_item("code_sha256", &o.code_sha256)?;
    d.set_item("code_fuel_used", o.code_fuel_used)?;
    d.set_item("memory_bytes", o.memory_bytes)?;
    d.set_item("memory_sha256", &o.memory_sha256)?;
    d.set_item("home", &o.home)?;
    d.set_item("sandbox_paths", &o.sandbox_paths)?;
    d.set_item("env_names", &o.env_names)?;
    d.set_item("wasm_sha256", &o.wasm_sha256)?;
    d.set_item("library_sha256", &o.library_sha256)?;
    d.set_item("wasiverse_version", &o.wasiverse_version)?;
    d.set_item("made_at", &o.made_at)?;
    d.set_item("made_from", &o.made_from)?;
    d.set_item("parent_memory_sha256", &o.parent_memory_sha256)?;
    Ok(d.into_any().unbind())
}

fn get_opt<'py, T: FromPyObjectOwned<'py>>(
    d: &Bound<'py, PyDict>,
    key: &str,
) -> PyResult<Option<T>> {
    match d.get_item(key)? {
        None => Ok(None),
        Some(v) if v.is_none() => Ok(None),
        Some(v) => v.extract::<T>().map(Some).map_err(Into::into),
    }
}

fn req_val<'py, T: FromPyObjectOwned<'py>>(d: &Bound<'py, PyDict>, key: &str) -> PyResult<T> {
    d.get_item(key)?
        .ok_or_else(|| PyValueError::new_err(format!("missing required key '{key}'")))?
        .extract::<T>()
        .map_err(Into::into)
}

fn req_str(d: &Bound<'_, PyDict>, key: &str) -> PyResult<String> {
    req_val::<String>(d, key)
}
