#![deny(unsafe_code)]
//! The front door's snapshot, bound for Python.

use crate::NativeSnapshotMismatch;
use crate::convert::origin_to_py;
use crate::front::error_to_py;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::path::PathBuf;
use wasiverse::{Error, Snapshot};

/// What a snapshot's own `load` or `save` refused, as the Python exception the library raises
/// for it. These two say a file that does not match, and a folder a live session may
/// write to, by the reason alone, as they always have; the front door's message, which a start
/// from a snapshot raises, names the kind first. Every other error is raised as the front
/// door's is anywhere.
fn refused(err: Error) -> PyErr {
    if let Some(reason) = wasiverse::internal::invalid_grant_detail(&err) {
        return PyValueError::new_err(reason.to_string());
    }
    match err {
        Error::SnapshotMismatch { reason, .. } => NativeSnapshotMismatch::new_err(reason),
        other => error_to_py(other),
    }
}

#[pyclass(name = "NativeSnapshot", module = "wasiverse._native")]
#[derive(Clone)]
pub struct NativeSnapshot {
    pub(crate) inner: Snapshot,
}

impl NativeSnapshot {
    pub fn from_core(inner: Snapshot) -> Self {
        Self { inner }
    }
}

#[pymethods]
impl NativeSnapshot {
    pub fn origin(&self, py: Python<'_>) -> PyResult<PyObject> {
        origin_to_py(py, self.inner.origin())
    }

    pub fn memory_bytes(&self) -> usize {
        self.inner.memory().len()
    }

    pub fn memory_sha256(&self) -> String {
        self.inner.origin().memory_sha256.clone()
    }

    pub fn save(&self, py: Python<'_>, path: &str) -> PyResult<()> {
        let target = PathBuf::from(path);
        let snap = self.inner.clone();
        py.allow_threads(move || snap.save(&target))
            .map_err(refused)
    }

    #[staticmethod]
    #[pyo3(signature = (path, max_bytes=None))]
    pub fn load(py: Python<'_>, path: &str, max_bytes: Option<usize>) -> PyResult<Self> {
        let target = PathBuf::from(path);
        let snap = py
            .allow_threads(move || Snapshot::load_with_max_bytes(&target, max_bytes))
            .map_err(refused)?;
        Ok(Self { inner: snap })
    }
}
