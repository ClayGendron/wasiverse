#![deny(unsafe_code)]
//! PyO3 stable-ABI (`abi3-py311`) native extension module `wasiverse._native`.

mod callers_code;
mod convert;
mod front;
mod front_session;
mod front_tools;
mod snapshot;

use front::{NativeRun, NativeWasiverse};
use pyo3::create_exception;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;
use snapshot::NativeSnapshot;

create_exception!(wasiverse._native, NativeArtifactsMissing, PyRuntimeError);
create_exception!(wasiverse._native, NativeDownloadFailed, PyRuntimeError);
create_exception!(wasiverse._native, NativeSnapshotMismatch, PyValueError);
create_exception!(wasiverse._native, NativeSnapshotFailed, PyRuntimeError);
create_exception!(wasiverse._native, NativeSessionEnded, PyRuntimeError);
create_exception!(wasiverse._native, NativeSessionBusy, PyRuntimeError);
create_exception!(wasiverse._native, NativeUnknownProgram, PyValueError);
create_exception!(wasiverse._native, NativeNotSupported, PyValueError);
create_exception!(wasiverse._native, NativePoolExhausted, PyRuntimeError);

/// The process's counters as they stand, all eight.
#[pyfunction]
fn native_stats(py: Python<'_>) -> PyResult<Py<PyAny>> {
    let snap = wasiverse::internal::stats();
    let d = PyDict::new(py);
    d.set_item("compiled", snap.compiled)?;
    d.set_item("loaded_from_cache", snap.loaded_from_cache)?;
    d.set_item("written_to_cache", snap.written_to_cache)?;
    d.set_item("snapshots_made", snap.snapshots_made)?;
    d.set_item("snapshot_starts", snap.snapshot_starts)?;
    d.set_item("sessions_open", snap.sessions_open)?;
    d.set_item("tool_threads_running", snap.tool_threads_running)?;
    d.set_item("tool_calls_left_running", snap.tool_calls_left_running)?;
    Ok(d.into_any().unbind())
}

/// Add `delta` to the process's count of threads running a tool call, for the threads Python
/// runs its tools on, and return the count after it; the count stops at zero.
#[pyfunction]
fn native_set_tool_threads_delta(delta: i64) -> u64 {
    wasiverse::internal::adjust_tool_threads(delta)
}

/// Call `callback` with the category and the message of each warning the engine gives, or stop
/// the calls with `None`. Python's lock is taken only for the call.
#[pyfunction]
#[pyo3(signature = (callback=None))]
fn native_set_warning_callback(callback: Option<Py<PyAny>>) {
    wasiverse::internal::on_warning(callback.map(|cb| {
        Box::new(move |category: &str, message: &str| {
            callers_code::call(|py| {
                let _ = cb.bind(py).call1((category, message));
            });
        }) as wasiverse::internal::OnWarning
    }));
}

/// The built-in catalog as the TOML the library was built with.
#[pyfunction]
fn native_catalog_manifest_toml() -> &'static str {
    wasiverse::internal::built_in_catalog_toml()
}

/// The front door's default folder of compiled modules, if the platform has one.
#[pyfunction]
fn native_default_cache_dir() -> Option<String> {
    wasiverse::Wasiverse::default_cache_folder().map(|p| p.to_string_lossy().into_owned())
}

/// The bytes a run's writable mounts may hold together, as the front door decides it from the
/// limits the caller named in `limits`; Python's served mounts count against it.
#[pyfunction]
fn native_staged_bytes_limit(limits: &Bound<'_, PyDict>) -> PyResult<usize> {
    let own = wasiverse::RunOptions::default();
    let mut options = wasiverse::RunOptions::default();
    options.max_memory_bytes = front::named(limits, "max_memory_bytes", own.max_memory_bytes)?;
    Ok(options.staged_bytes_limit())
}

/// Every word of each set that says how a run, a session, or a write ended, as the library's
/// enums give them, for the tests that hold Python's and Node's types to them. Only a build for
/// tests has it: the words a caller reads are the typed sets Python declares.
#[cfg(feature = "test-switches")]
#[pyfunction]
fn native_ending_words() -> Vec<(&'static str, Vec<&'static str>)> {
    fn words<T>(all: &'static [T], word: fn(&'static T) -> &'static str) -> Vec<&'static str> {
        all.iter().map(word).collect()
    }
    vec![
        ("stopped", words(wasiverse::StopReason::ALL, |w| w.as_str())),
        (
            "ended_reason",
            words(wasiverse::SessionEnd::ALL, |w| w.as_str()),
        ),
        (
            "shutdown_outcome",
            words(wasiverse::ShutdownOutcome::ALL, |w| w.as_str()),
        ),
        ("at", words(wasiverse::RefusedAt::ALL, |w| w.as_str())),
        ("cause", words(wasiverse::RefusedCause::ALL, |w| w.as_str())),
    ]
}

/// Download and SHA-256 verify pinned catalog program assets (and matching platform `.cwasm`
/// into the guarded module cache) through the front door's download.
#[pyfunction]
#[pyo3(signature = (programs, store_dir=None, cache_dir=None, disable_cache=false, cpu_profile="portable", base_url=None, manifest_path=None, from_dir=None, catalog=None))]
#[allow(clippy::too_many_arguments)]
fn native_download_programs(
    py: Python<'_>,
    programs: Vec<String>,
    store_dir: Option<String>,
    cache_dir: Option<String>,
    disable_cache: bool,
    cpu_profile: &str,
    base_url: Option<String>,
    manifest_path: Option<String>,
    from_dir: Option<String>,
    catalog: Option<String>,
) -> PyResult<Vec<Py<PyAny>>> {
    download_programs(
        py,
        programs,
        store_dir,
        cache_dir,
        disable_cache,
        cpu_profile,
        base_url,
        manifest_path,
        from_dir,
        catalog,
        false,
    )
}

/// The download above, in a build made for tests, where a catalog of the caller's own may put
/// the compiled modules it pins into an explicit cache folder of the caller's own. A cache entry
/// does not record who put it there, and the engine loads it as native code, so a build that
/// ships has no such function.
#[cfg(feature = "test-switches")]
#[pyfunction]
#[pyo3(signature = (programs, store_dir=None, cache_dir=None, disable_cache=false, cpu_profile="portable", base_url=None, manifest_path=None, from_dir=None, catalog=None))]
#[allow(clippy::too_many_arguments)]
fn native_download_test_catalog_modules(
    py: Python<'_>,
    programs: Vec<String>,
    store_dir: Option<String>,
    cache_dir: Option<String>,
    disable_cache: bool,
    cpu_profile: &str,
    base_url: Option<String>,
    manifest_path: Option<String>,
    from_dir: Option<String>,
    catalog: Option<String>,
) -> PyResult<Vec<Py<PyAny>>> {
    download_programs(
        py,
        programs,
        store_dir,
        cache_dir,
        disable_cache,
        cpu_profile,
        base_url,
        manifest_path,
        from_dir,
        catalog,
        true,
    )
}

/// Whether a catalog of the caller's own may install the compiled modules it pins: only in a
/// build made for tests, when the call asks for it, into an explicit cache folder of its own.
#[cfg(feature = "test-switches")]
fn custom_catalog_installs(
    test_catalog_modules: bool,
    disable_cache: bool,
    cache_dir: Option<&str>,
) -> PyResult<bool> {
    if !test_catalog_modules || disable_cache {
        return Ok(false);
    }
    if cache_dir.is_none() {
        return Err(PyValueError::new_err(
            "native_download_test_catalog_modules needs a cache_dir of the caller's own, \
             not a default one",
        ));
    }
    Ok(true)
}

#[cfg(not(feature = "test-switches"))]
fn custom_catalog_installs(_: bool, _: bool, _: Option<&str>) -> PyResult<bool> {
    Ok(false)
}

#[allow(clippy::too_many_arguments)]
fn download_programs(
    py: Python<'_>,
    programs: Vec<String>,
    store_dir: Option<String>,
    cache_dir: Option<String>,
    disable_cache: bool,
    cpu_profile: &str,
    base_url: Option<String>,
    manifest_path: Option<String>,
    from_dir: Option<String>,
    catalog: Option<String>,
    test_catalog_modules: bool,
) -> PyResult<Vec<Py<PyAny>>> {
    use std::path::PathBuf;
    use wasiverse::internal::{CacheConfig, PoolConfig};

    if cpu_profile != "portable" && cpu_profile != "native" {
        return Err(PyValueError::new_err(format!(
            "cpu_profile must be 'portable' or 'native', got {cpu_profile:?}"
        )));
    }
    if manifest_path.is_some() && catalog.is_some() {
        return Err(PyValueError::new_err(
            "a catalog file and a catalog that stands in cannot be combined",
        ));
    }
    // A catalog that stands in for the built-in one is the only one this download reads.
    let is_custom_manifest = manifest_path.is_some() || catalog.is_some();
    let chosen = match manifest_path.as_deref() {
        None if catalog.is_some() => front::parse_catalog(catalog.as_deref().unwrap_or(""))?,
        Some(path) => {
            let text = wasiverse::internal::read_file_text(path.as_ref()).map_err(|e| {
                PyRuntimeError::new_err(format!("cannot read the catalog '{path}': {e}"))
            })?;
            wasiverse::internal::catalog_from_toml(&text)
                .map_err(|e| PyValueError::new_err(format!("invalid catalog '{path}': {e}")))?
        }
        None => {
            wasiverse::internal::catalog_from_toml(wasiverse::internal::built_in_catalog_toml())
                .map_err(|e| {
                    PyRuntimeError::new_err(format!("the built-in catalog does not parse: {e}"))
                })?
        }
    };

    let resolved_store = match store_dir {
        Some(d) => PathBuf::from(d),
        None => wasiverse::Wasiverse::default_store_folder().map_err(front::error_to_py)?,
    };

    let allow_cwasm = if is_custom_manifest {
        custom_catalog_installs(test_catalog_modules, disable_cache, cache_dir.as_deref())?
    } else {
        !disable_cache
    };

    let profile = cpu_profile.to_string();
    let verified = py.detach(move || -> PyResult<Vec<wasiverse::DownloadedFile>> {
        let engine = |e: wasiverse::Error| PyValueError::new_err(e.to_string());
        // A download that may not install compiled modules opens no cache folder at all.
        let cache_cfg = CacheConfig {
            dir: if allow_cwasm {
                cache_dir
                    .map(PathBuf::from)
                    .or_else(wasiverse::Wasiverse::default_cache_folder)
            } else {
                None
            },
            ..CacheConfig::default()
        };
        let mut pool_cfg = PoolConfig::on_demand();
        pool_cfg.cpu_profile = profile;
        let store = wasiverse::internal::store_of(resolved_store, chosen);
        let door = wasiverse::internal::from_parts(store, pool_cfg, cache_cfg).map_err(engine)?;
        // The front door decides whether a download installs compiled modules, as every
        // download does; a catalog of the caller's own is let in only where it allowed one.
        #[cfg(feature = "test-switches")]
        let door = {
            let mut door = door;
            if is_custom_manifest && allow_cwasm {
                wasiverse::internal::allow_test_catalog_modules(&mut door).map_err(engine)?;
            }
            door
        };
        // "all" names every program of the catalog, by tier and then name; the front door
        // resolves and checks the rest.
        let mut selected: Vec<String> = Vec::new();
        for item in programs {
            let names: Vec<String> = if item == "all" {
                door.catalog().into_iter().map(|p| p.name).collect()
            } else {
                vec![item]
            };
            for name in names {
                if !selected.contains(&name) {
                    selected.push(name);
                }
            }
        }
        let names: Vec<&str> = selected.iter().map(String::as_str).collect();
        let from = match (from_dir.as_deref(), base_url.as_deref()) {
            (Some(dir), _) => wasiverse::DownloadFrom::Folder(std::path::Path::new(dir)),
            (None, Some(url)) => wasiverse::DownloadFrom::Mirror(url),
            (None, None) => wasiverse::DownloadFrom::Release,
        };
        door.download_with(&names, from, &mut |_, _, _| {})
            .map_err(front::error_to_py)
    })?;

    let mut out = Vec::with_capacity(verified.len());
    for vf in verified {
        let d = PyDict::new(py);
        d.set_item("program", vf.program)?;
        d.set_item("role", vf.role)?;
        d.set_item("path", vf.path.to_string_lossy().into_owned())?;
        d.set_item("sha256", vf.sha256)?;
        d.set_item("size_bytes", vf.size_bytes)?;
        out.push(d.into_any().unbind());
    }
    Ok(out)
}

#[pymodule]
fn _native(py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<NativeWasiverse>()?;
    m.add_class::<NativeRun>()?;
    m.add_class::<front_tools::NativeRunningCalls>()?;
    m.add_class::<front_session::NativeDoorSession>()?;
    m.add_class::<NativeSnapshot>()?;
    m.add(
        "NativeArtifactsMissing",
        py.get_type::<NativeArtifactsMissing>(),
    )?;
    m.add(
        "NativeDownloadFailed",
        py.get_type::<NativeDownloadFailed>(),
    )?;
    m.add(
        "NativeSnapshotMismatch",
        py.get_type::<NativeSnapshotMismatch>(),
    )?;
    m.add(
        "NativeSnapshotFailed",
        py.get_type::<NativeSnapshotFailed>(),
    )?;
    m.add("NativeSessionEnded", py.get_type::<NativeSessionEnded>())?;
    m.add("NativeSessionBusy", py.get_type::<NativeSessionBusy>())?;
    m.add(
        "NativeUnknownProgram",
        py.get_type::<NativeUnknownProgram>(),
    )?;
    m.add("NativeNotSupported", py.get_type::<NativeNotSupported>())?;
    m.add("NativePoolExhausted", py.get_type::<NativePoolExhausted>())?;
    m.add("MAX_NAME_BYTES", wasiverse::internal::MAX_NAME_BYTES)?;
    m.add_function(wrap_pyfunction!(native_stats, m)?)?;
    m.add_function(wrap_pyfunction!(front_session::native_settled_limits, m)?)?;
    m.add_function(wrap_pyfunction!(front::deterministic_preset, m)?)?;
    m.add_function(wrap_pyfunction!(native_set_tool_threads_delta, m)?)?;
    m.add_function(wrap_pyfunction!(native_set_warning_callback, m)?)?;
    m.add_function(wrap_pyfunction!(callers_code::native_end_callers_code, m)?)?;
    m.add_function(wrap_pyfunction!(
        callers_code::native_callers_code_under_way,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        callers_code::native_forget_callers_code,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(native_catalog_manifest_toml, m)?)?;
    m.add_function(wrap_pyfunction!(native_default_cache_dir, m)?)?;
    m.add_function(wrap_pyfunction!(native_staged_bytes_limit, m)?)?;
    #[cfg(feature = "test-switches")]
    m.add_function(wrap_pyfunction!(native_ending_words, m)?)?;
    m.add_function(wrap_pyfunction!(native_download_programs, m)?)?;
    #[cfg(feature = "test-switches")]
    m.add_function(wrap_pyfunction!(native_download_test_catalog_modules, m)?)?;
    Ok(())
}
