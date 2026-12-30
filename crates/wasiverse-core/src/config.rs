#![forbid(unsafe_code)]
//! Configuration structs and safe defaults for the sandbox engine, runs, sessions, and outputs.

use crate::snapshot_memory::SnapshotMemory;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use wasiverse_wasi_p1::{
    DEFAULT_MAX_FILE_CALLS, DEFAULT_MAX_OPEN_FILES, DEFAULT_OUTPUT_BYTES, Determinism, MountSpec,
    OutputKeep,
};

/// Default memory limit per guest instance (1 GiB).
pub const DEFAULT_MEMORY_BYTES: usize = 1024 * 1024 * 1024;
/// Maximum configurable 32-bit WebAssembly memory size (4 GiB).
pub const MAX_MEMORY_BYTES: usize = 4 * 1024 * 1024 * 1024;
/// Default call deadline (60 seconds).
pub const DEFAULT_DEADLINE_S: f64 = 60.0;
/// Default fuel slice yielded between fiber steps (10 million instructions).
pub const DEFAULT_FUEL_SLICE: u64 = 10_000_000;
/// Default raw host door request cap (1 MiB).
pub const DEFAULT_HOST_REQUEST_BYTES: usize = 1024 * 1024;
/// Default guest Wasm stack limit (8 MiB, sized for deep Python recursion).
pub const DEFAULT_MAX_WASM_STACK: usize = 8 * 1024 * 1024;
/// Default fiber async stack size (16 MiB, strictly above `max_wasm_stack`).
pub const DEFAULT_ASYNC_STACK_SIZE: usize = 16 * 1024 * 1024;
/// Default pooling instance count.
pub const DEFAULT_POOL_INSTANCES: u32 = 16;
/// Default pooling table element limit (sized above CPython's 52,460 function-table slots).
pub const DEFAULT_TABLE_ELEMENTS: u32 = 100_000;
/// Default pooling core instance size ceiling (4 MiB).
pub const DEFAULT_MAX_CORE_INSTANCE_SIZE: usize = 4 * 1024 * 1024;
/// Default copy-on-write dense memory image size (64 MiB).
pub const DEFAULT_DENSE_IMAGE_SIZE: u64 = 64 * 1024 * 1024;
/// Default epoch ticker interval (10 milliseconds).
pub const DEFAULT_EPOCH_TICK_MS: u64 = 10;
/// Default session idle timeout (900 seconds).
pub const DEFAULT_SESSION_IDLE_S: f64 = 900.0;
/// Default session shutdown budget (5 seconds).
pub const DEFAULT_SESSION_SHUTDOWN_S: f64 = 5.0;

/// Pooling and engine geometry configuration.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PoolConfig {
    /// Enable the pooling allocator (when false, uses Wasmtime's on-demand allocator).
    pub enabled: bool,
    /// Maximum concurrent guest instances in the pool (`N`).
    pub total_core_instances: u32,
    /// Maximum linear memory size per pooled slot (up to 4 GiB).
    pub max_memory_size: usize,
    /// Maximum function table elements per pooled slot.
    pub table_elements: u32,
    /// Maximum Wasmtime core instance metadata size.
    pub max_core_instance_size: usize,
    /// Guaranteed dense copy-on-write initial memory image size.
    pub memory_guaranteed_dense_image_size: u64,
    /// Resident linear memory bytes that each of the pool's memories keeps warm on Linux between
    /// runs. The pool has eight memories for each instance.
    pub linear_memory_keep_resident: usize,
    /// Guest Wasm call-stack ceiling (must be strictly less than `async_stack_size`).
    pub max_wasm_stack: usize,
    /// Fiber async stack size (must be strictly greater than `max_wasm_stack`).
    pub async_stack_size: usize,
    /// Optional NaN canonicalization for cross-architecture floating-point determinism.
    pub canonicalize_nans: bool,
    /// Optional target CPU profile string recorded in cache keys (`"native"` or `"portable"`).
    pub cpu_profile: String,
}

impl Default for PoolConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            total_core_instances: DEFAULT_POOL_INSTANCES,
            max_memory_size: DEFAULT_MEMORY_BYTES,
            table_elements: DEFAULT_TABLE_ELEMENTS,
            max_core_instance_size: DEFAULT_MAX_CORE_INSTANCE_SIZE,
            memory_guaranteed_dense_image_size: DEFAULT_DENSE_IMAGE_SIZE,
            linear_memory_keep_resident: 1024 * 1024,
            max_wasm_stack: DEFAULT_MAX_WASM_STACK,
            async_stack_size: DEFAULT_ASYNC_STACK_SIZE,
            canonicalize_nans: false,
            cpu_profile: "portable".to_string(),
        }
    }
}

impl PoolConfig {
    /// Lightweight preset for small test pools and single-slot crash containment suites.
    pub fn single_slot() -> Self {
        Self {
            total_core_instances: 1,
            max_memory_size: 128 * 1024 * 1024,
            memory_guaranteed_dense_image_size: 16 * 1024 * 1024,
            linear_memory_keep_resident: 0,
            max_wasm_stack: 2 * 1024 * 1024,
            async_stack_size: 4 * 1024 * 1024,
            ..Self::default()
        }
    }

    /// On-demand allocator preset useful for long-lived sessions that must not occupy pool slots.
    pub fn on_demand() -> Self {
        Self {
            enabled: false,
            ..Self::default()
        }
    }
}

/// Output stream capture settings.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OutputConfig {
    pub limit_bytes: Option<usize>,
    pub keep: OutputKeep,
    pub stream_to_host: bool,
}

impl Default for OutputConfig {
    fn default() -> Self {
        Self {
            limit_bytes: Some(DEFAULT_OUTPUT_BYTES),
            keep: OutputKeep::Head,
            stream_to_host: false,
        }
    }
}

/// Host directory grant declaration validated by `grants.rs` before mounting.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HostGrant {
    pub host_path: PathBuf,
    pub guest_path: String,
    pub writable: bool,
}

/// Guest entrypoint mode.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum Entrypoint {
    /// Standard WASI preview1 command (`_start`).
    Command,
    /// Reactor module with optional `_initialize` followed by `run() -> i32`.
    ReactorRun,
    /// Reactor module with explicit named zero-arg or `(i32, i32) -> i32` export.
    NamedExport(String),
}

/// Process-wide safe default limits.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Defaults {
    pub max_memory_bytes: Option<usize>,
    pub timeout_s: Option<f64>,
    pub max_output_bytes: Option<usize>,
    pub max_fuel: Option<u64>,
    pub fuel_slice: u64,
    pub max_file_calls: Option<u64>,
    pub max_open_files: Option<usize>,
    pub max_host_call_bytes: Option<usize>,
    pub session_idle_s: Option<f64>,
    /// A session's age limit. None by default: a session ends when it is closed or idle.
    pub session_lifetime_s: Option<f64>,
    pub session_shutdown_s: f64,
}

impl Default for Defaults {
    fn default() -> Self {
        Self {
            max_memory_bytes: Some(DEFAULT_MEMORY_BYTES),
            timeout_s: Some(DEFAULT_DEADLINE_S),
            max_output_bytes: Some(DEFAULT_OUTPUT_BYTES),
            max_fuel: None,
            fuel_slice: DEFAULT_FUEL_SLICE,
            max_file_calls: Some(DEFAULT_MAX_FILE_CALLS),
            max_open_files: Some(DEFAULT_MAX_OPEN_FILES),
            max_host_call_bytes: Some(DEFAULT_HOST_REQUEST_BYTES),
            session_idle_s: Some(DEFAULT_SESSION_IDLE_S),
            session_lifetime_s: None,
            session_shutdown_s: DEFAULT_SESSION_SHUTDOWN_S,
        }
    }
}

/// Configuration for a single `StepMachine` guest run.
pub struct RunConfig {
    pub entrypoint: Entrypoint,
    pub args: Vec<String>,
    pub env: BTreeMap<String, String>,
    pub stdin: Vec<u8>,
    pub mounts: Vec<MountSpec>,
    pub max_memory_bytes: Option<usize>,
    pub max_fuel: Option<u64>,
    pub fuel_slice: u64,
    pub deadline: Option<Duration>,
    pub output: OutputConfig,
    pub max_file_calls: Option<u64>,
    pub max_open_files: Option<usize>,
    pub host_door_enabled: bool,
    pub max_host_call_bytes: Option<usize>,
    /// When true, over-cap door frames copy zero bytes and yield `ToolCallOversize` so the host
    /// can emit a structured `too_large` reply; when false, they immediately return `-2`.
    pub yield_oversize_door: bool,
    pub determinism: Determinism,
    /// The snapshot's memory the program starts from.
    pub snapshot_image: Option<Arc<SnapshotMemory>>,
    /// The guest's working directory, an absolute guest path that a mount of the call's own
    /// serves (`/` always is). The core checks it and sets `PWD`, which the guest enters at its
    /// start; `None` sets nothing, and `env` may never name `PWD` (see [`crate::cwd`]).
    pub cwd: Option<String>,
}

impl Default for RunConfig {
    fn default() -> Self {
        let d = Defaults::default();
        Self {
            entrypoint: Entrypoint::Command,
            args: Vec::new(),
            env: BTreeMap::new(),
            stdin: Vec::new(),
            mounts: Vec::new(),
            max_memory_bytes: d.max_memory_bytes,
            max_fuel: d.max_fuel,
            fuel_slice: d.fuel_slice,
            deadline: d.timeout_s.map(Duration::from_secs_f64),
            output: OutputConfig::default(),
            max_file_calls: d.max_file_calls,
            max_open_files: d.max_open_files,
            host_door_enabled: false,
            max_host_call_bytes: d.max_host_call_bytes,
            yield_oversize_door: false,
            determinism: Determinism::default(),
            snapshot_image: None,
            cwd: None,
        }
    }
}

/// Configuration for opening a persistent `SessionMachine`.
pub struct SessionConfig {
    pub args: Vec<String>,
    pub env: BTreeMap<String, String>,
    pub mounts: Vec<MountSpec>,
    pub max_memory_bytes: Option<usize>,
    pub default_fuel_limit: Option<u64>,
    pub fuel_slice: u64,
    pub default_deadline: Option<Duration>,
    pub default_output: OutputConfig,
    pub max_file_calls: Option<u64>,
    pub max_open_files: Option<usize>,
    pub host_door_enabled: bool,
    pub max_host_call_bytes: Option<usize>,
    pub yield_oversize_door: bool,
    pub determinism: Determinism,
    pub snapshot_image: Option<Arc<SnapshotMemory>>,
    pub idle_timeout: Option<Duration>,
    pub lifetime: Option<Duration>,
    pub shutdown_timeout: Duration,
    /// The session's working directory, set once at its opening, by the rule of
    /// [`RunConfig::cwd`]. A turn that changes directory changes it for later turns; `PWD` stays
    /// this value. A starting image is made with none.
    pub cwd: Option<String>,
}

impl Default for SessionConfig {
    fn default() -> Self {
        let d = Defaults::default();
        Self {
            args: Vec::new(),
            env: BTreeMap::new(),
            mounts: Vec::new(),
            max_memory_bytes: d.max_memory_bytes,
            default_fuel_limit: d.max_fuel,
            fuel_slice: d.fuel_slice,
            default_deadline: d.timeout_s.map(Duration::from_secs_f64),
            default_output: OutputConfig::default(),
            max_file_calls: d.max_file_calls,
            max_open_files: d.max_open_files,
            host_door_enabled: false,
            max_host_call_bytes: d.max_host_call_bytes,
            yield_oversize_door: false,
            determinism: Determinism::default(),
            snapshot_image: None,
            idle_timeout: d.session_idle_s.map(Duration::from_secs_f64),
            lifetime: d.session_lifetime_s.map(Duration::from_secs_f64),
            shutdown_timeout: Duration::from_secs_f64(d.session_shutdown_s),
            cwd: None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_session_ends_on_idle_by_default_and_has_no_lifetime_unless_given() {
        let d = Defaults::default();
        assert_eq!(
            (d.session_idle_s, d.session_lifetime_s),
            (Some(900.0), None)
        );
        let cfg = SessionConfig::default();
        assert_eq!(cfg.idle_timeout, Some(Duration::from_secs(900)));
        assert_eq!(cfg.lifetime, None);
    }
}
