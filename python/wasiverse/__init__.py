"""wasiverse: sandboxed WebAssembly runtimes backed by a single Rust Wasmtime core.

Importing this package loads no native WebAssembly engine until execution (`run`, `run_async`,
`run_wasm`, `run_wasm_async`, `open_session`, `make_snapshot`, `Snapshot.load`, or `stats`).
`catalog()` and `manual()` load the native module to read the compiled-in catalog, but they
start no engine and compile nothing.
"""

from __future__ import annotations

from wasiverse._artifacts import catalog, manual
from wasiverse._download import download
from wasiverse._packages import Package, packages
from wasiverse._runner import (
    run,
    run_async,
    run_wasm,
    run_wasm_async,
    stats,
)
from wasiverse._session import Session, open_session
from wasiverse._snapshot import Snapshot, make_snapshot
from wasiverse._types import (
    Completed,
    Determinism,
    Display,
    DownloadedFile,
    DownloadFailed,
    Errno,
    FileFault,
    FileProvider,
    FileRecord,
    Grant,
    HandleFileProvider,
    MemorySource,
    Mount,
    NotDownloaded,
    NotSupported,
    OutputChunk,
    OutputFeed,
    PoolExhausted,
    Program,
    RefusedAt,
    RefusedCause,
    RefusedWrite,
    SessionBusy,
    SessionEnd,
    SessionEnded,
    ShutdownOutcome,
    SnapshotFailed,
    SnapshotMismatch,
    SnapshotOrigin,
    Stat,
    StopReason,
    UnknownProgram,
    WritableFileProvider,
)
from wasiverse._wasiverse import Wasiverse
from wasiverse.tools import ToolDenied, ToolError

__version__ = "0.1.1rc1"

__all__ = [
    "Completed",
    "Determinism",
    "Display",
    "DownloadFailed",
    "DownloadedFile",
    "Errno",
    "FileFault",
    "FileProvider",
    "FileRecord",
    "Grant",
    "HandleFileProvider",
    "MemorySource",
    "Mount",
    "NotDownloaded",
    "NotSupported",
    "OutputChunk",
    "OutputFeed",
    "Package",
    "PoolExhausted",
    "Program",
    "RefusedAt",
    "RefusedCause",
    "RefusedWrite",
    "Session",
    "SessionBusy",
    "SessionEnd",
    "SessionEnded",
    "ShutdownOutcome",
    "Snapshot",
    "SnapshotFailed",
    "SnapshotMismatch",
    "SnapshotOrigin",
    "Stat",
    "StopReason",
    "ToolDenied",
    "ToolError",
    "UnknownProgram",
    "Wasiverse",
    "WritableFileProvider",
    "catalog",
    "download",
    "make_snapshot",
    "manual",
    "open_session",
    "packages",
    "run",
    "run_async",
    "run_wasm",
    "run_wasm_async",
    "stats",
]
