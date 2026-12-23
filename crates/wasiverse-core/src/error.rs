#![forbid(unsafe_code)]
//! Core error taxonomy and guest termination classifications for wasiverse.

use thiserror::Error;
use wasiverse_wasi_p1::Errno;

/// How a guest execution terminated.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Termination {
    /// Guest exited normally with an exit code masked to `0..=255`.
    Exited(u8),
    /// Guest exhausted its configured fuel cap.
    OutOfFuel,
    /// Guest exceeded its wall-clock deadline.
    Deadline,
    /// Guest was cancelled via its cancel handle.
    Cancelled,
    /// Guest exceeded its configured `max_file_calls` limit.
    OutOfFileCalls,
    /// Guest trapped or failed instantiation because it exceeded `memory_limit`.
    MemoryLimitExceeded,
    /// Guest threw a WebAssembly exception that was not caught.
    UncaughtException,
    /// Guest stopped with another WebAssembly trap.
    Trap(String),
}

impl Termination {
    /// Exit code if the guest exited normally, or `None` if it trapped or was stopped.
    pub fn exit_code(&self) -> Option<u8> {
        match self {
            Self::Exited(code) => Some(*code),
            _ => None,
        }
    }

    /// The word for why the guest was stopped, or a trap's text, or `None` on a normal exit.
    pub fn stop_word(&self) -> Option<&str> {
        match self {
            Self::Exited(_) => None,
            Self::OutOfFuel => Some("out of fuel"),
            Self::Deadline => Some("timeout"),
            Self::Cancelled => Some("cancelled"),
            Self::OutOfFileCalls => Some("out of file calls"),
            Self::MemoryLimitExceeded => Some("memory limit exceeded"),
            Self::UncaughtException => Some("uncaught exception"),
            Self::Trap(msg) => Some(msg),
        }
    }

    /// [`Self::stop_word`], owned.
    pub fn trapped_string(&self) -> Option<String> {
        self.stop_word().map(str::to_string)
    }
}

/// Host-side errors raised by `wasiverse-core` (distinct from guest termination values).
#[derive(Debug, Error)]
pub enum CoreError {
    #[error("engine configuration error: {0}")]
    EngineConfig(String),
    #[error("every pooled instance is in use: wait for a run to end, or run without pooling")]
    PoolExhausted,
    #[error(
        "this process was forked after its WebAssembly engine started, and a forked copy cannot run programs: make the first wasiverse call after the fork, or start the worker with the spawn method"
    )]
    ForkAfterEngine,
    /// A signal Wasmtime catches a program's faults with has another handler now, installed after
    /// the engine started. A fault would reach that handler, which may end or hang the process,
    /// so no program code runs. A handler installed before the engine starts is safe, since the
    /// engine's goes in front of it and passes it every fault that is not a program's.
    #[error(
        "this process's handler for {signal} was replaced after its WebAssembly engine started, so the program was not run, since a fault in it could end or hang the process. Install your handler for {signals} before the engine starts, and the engine passes it every fault that is not a program's"
    )]
    TrapHandlerReplaced { signal: String, signals: String },
    #[error("disallowed import `{module}::{name}`: {reason}")]
    DisallowedImport {
        module: String,
        name: String,
        reason: String,
    },
    #[error("the program lacks the export `{0}`")]
    MissingExport(String),
    /// The caller's code that serves a mount panicked as it answered a call.
    #[error("the provider of the mount at {mount} panicked: {said}")]
    MountPanicked { mount: String, said: String },
    #[error("step machine protocol violation: {0}")]
    ProtocolViolation(String),
    #[error("session has ended: {reason}")]
    SessionEnded { reason: String },
    #[error("invalid grant or mount configuration: {0}")]
    InvalidGrant(String),
    /// A working directory the core refuses: its spelling, `PWD` in the environment, or a `cwd`
    /// that no root, grant or mount of the call serves.
    #[error("{0}")]
    InvalidCwd(String),
    #[error("snapshot mismatch: {0}")]
    SnapshotMismatch(String),
    /// A WebAssembly file of the caller's own, or of a catalog of the caller's own, over a compile
    /// limit, refused before it was compiled. Its message names the limit.
    #[error("{0}")]
    OverCompileLimit(String),
    /// A snapshot, or a part of its file, over a size limit: the memory limit a start was given,
    /// the most a load reads, or the most a header may hold. It is a limit, not a sign that the
    /// snapshot is another program's, so its message stands alone.
    #[error("{0}")]
    SnapshotTooLarge(String),
    #[error("snapshot failed ({reason}): {message}")]
    SnapshotFailed {
        reason: String,
        message: String,
        output: Option<Box<crate::step::RunOutput>>,
    },
    #[error("unverified compiled program refused: {0}")]
    UnverifiedModule(String),
    #[error("catalog error: {0}")]
    Catalog(#[from] wasiverse_catalog::Error),
    #[error("WASI setup error: {0:?}")]
    WasiSetup(Errno),
    #[error("download or verification failed: {0}")]
    Artifact(String),
    #[error("Wasmtime error: {0}")]
    Wasmtime(String),
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),
}

/// The error for `wasm`, whose compile failed with `why`, in words that begin with `what`. The
/// compiler's own words show the first bytes of a file that is no module at all. A caller may have
/// named any file of the host's, and the words may reach someone else, so they leave the bytes out.
#[cfg(feature = "cranelift")]
pub(crate) fn not_compiled(what: &str, wasm: &[u8], why: &wasmtime::Error) -> CoreError {
    if wasm.starts_with(b"\0asm") {
        CoreError::Wasmtime(format!("{what}: {why:#}"))
    } else {
        CoreError::Wasmtime(format!("{what}: it is not a WebAssembly module"))
    }
}
