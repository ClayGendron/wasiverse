#![deny(unsafe_code)]
//! Starting images from Node and Bun: what a session's snapshot returns, saved to a file and
//! loaded again, for a session or a run of the same program to start from.

use crate::convert::lib_err;
use napi::Result;
use napi::bindgen_prelude::Buffer;
use napi_derive::napi;
use serde_json::{Value, json};
use std::path::Path;
use std::sync::Arc;
use wasiverse::Snapshot;

/// A starting image and where it came from.
#[napi]
pub struct NativeSnapshot {
    pub(crate) inner: Arc<Snapshot>,
}

impl NativeSnapshot {
    pub(crate) fn new(snapshot: Snapshot) -> Self {
        Self {
            inner: Arc::new(snapshot),
        }
    }
}

#[napi]
impl NativeSnapshot {
    /// Where the image came from: Python's and Rust's fields, named in camelCase.
    #[napi(getter, catch_unwind)]
    pub fn origin(&self) -> Value {
        let o = self.inner.origin();
        json!({
            "program": o.program,
            "madeFrom": o.made_from,
            "code": o.code,
            "codeSha256": o.code_sha256,
            "codeFuelUsed": o.code_fuel_used,
            "memoryBytes": o.memory_bytes,
            "memorySha256": o.memory_sha256,
            "home": o.home,
            "sandboxPaths": o.sandbox_paths,
            "envNames": o.env_names,
            "wasmSha256": o.wasm_sha256,
            "librarySha256": o.library_sha256,
            "wasiverseVersion": o.wasiverse_version,
            "madeAt": o.made_at,
            "parentMemorySha256": o.parent_memory_sha256,
        })
    }

    /// The program's linear memory when the snapshot was taken. It is a copy, since JavaScript can
    /// write into a `Buffer`, and every later start reads the snapshot's own bytes.
    #[napi(getter, catch_unwind)]
    pub fn memory(&self) -> Buffer {
        Buffer::from(self.inner.memory().to_vec())
    }

    /// Save to `path` with owner-only permissions, replacing any file there in one step.
    #[napi(catch_unwind)]
    pub fn save(&self, path: String) -> Result<()> {
        self.inner.save(Path::new(&path)).map_err(lib_err)
    }

    /// Load a saved image, checking its header and its digest.
    #[napi(factory, catch_unwind)]
    pub fn load(path: String) -> Result<Self> {
        Snapshot::load(Path::new(&path))
            .map(Self::new)
            .map_err(lib_err)
    }
}
