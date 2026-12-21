"""The public entries that run a catalog program: `run`, `run_async` and `stats`.

Each checks its arguments on the calling thread, then wasiverse runs the program; see
`_run` for the call and `_drive` for the loop that answers it.
"""

from __future__ import annotations

import concurrent.futures
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal

from wasiverse import _run
from wasiverse._process import process
from wasiverse._snapshot import Snapshot
from wasiverse._types import (
    _UNSET,
    Completed,
    Determinism,
    Grant,
    Mount,
    OutputChunk,
)
from wasiverse.tools import Tool, ToolCall


def stats() -> dict[str, int]:
    """Return a snapshot of the process-wide counters."""
    state = process()
    native = state.load_native()
    with state.native_call():
        return dict(native.native_stats())


def _run_sync_impl(params: Mapping[str, Any]) -> Completed:
    checked = _run.check_run(params, asynchronous=False)
    return _run.run_sync(_run.front_call(checked, params), params["cancel"])


async def _run_async_impl(
    params: Mapping[str, Any], executor: concurrent.futures.Executor | None
) -> Completed:
    checked = _run.check_run(params, asynchronous=True)
    return await _run.run_async(_run.front_call(checked, params, asynchronous=True), executor)


def run(
    program: str,
    args: Iterable[str] = (),
    *,
    root: str | os.PathLike[str] | bool | None = False,
    grants: Iterable[Grant] = (),
    mounts: Iterable[Mount] = (),
    import_path: Iterable[str] = (),
    local_imports: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    stdin: bytes | bytearray | memoryview | None = None,
    on_host_call: Callable[[bytes], bytes | bytearray | memoryview] | None = None,
    snapshot: Snapshot | None = None,
    max_fuel: int | None = None,
    timeout_s: float | None = _UNSET,
    max_memory_bytes: int | None = _UNSET,
    max_output_bytes: int | None = _UNSET,
    cancel: threading.Event | None = None,
    max_file_calls: int | None = _UNSET,
    tools: Iterable[Tool | Callable[..., Any]] | None = None,
    gate: Callable[[ToolCall], Any] | None = None,
    max_tool_requests: int | None = _UNSET,
    max_host_call_bytes: int | None = _UNSET,
    max_tool_request_bytes: int | None = _UNSET,
    max_open_files: int | None = _UNSET,
    max_staged_bytes: int | None = None,
    on_output: Callable[[OutputChunk], object] | None = None,
    output_keep: Literal["head", "tail"] = "head",
    results: bool = False,
    figures: bool = False,
    determinism: Determinism | None = None,
) -> Completed:
    """Run the program named `program` with `args` in a sandbox, synchronously, and return its
    `Completed` result."""
    return _run_sync_impl(_run.call_params(locals()))


async def run_async(
    program: str,
    args: Iterable[str] = (),
    *,
    root: str | os.PathLike[str] | bool | None = False,
    grants: Iterable[Grant] = (),
    mounts: Iterable[Mount] = (),
    import_path: Iterable[str] = (),
    local_imports: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    stdin: bytes | bytearray | memoryview | None = None,
    on_host_call: Callable[[bytes], bytes | bytearray | memoryview] | None = None,
    snapshot: Snapshot | None = None,
    max_fuel: int | None = None,
    timeout_s: float | None = _UNSET,
    max_memory_bytes: int | None = _UNSET,
    max_output_bytes: int | None = _UNSET,
    executor: concurrent.futures.Executor | None = None,
    max_file_calls: int | None = _UNSET,
    tools: Iterable[Tool | Callable[..., Any]] | None = None,
    gate: Callable[[ToolCall], Any] | None = None,
    max_tool_requests: int | None = _UNSET,
    max_host_call_bytes: int | None = _UNSET,
    max_tool_request_bytes: int | None = _UNSET,
    max_open_files: int | None = _UNSET,
    max_staged_bytes: int | None = None,
    on_output: Callable[[OutputChunk], object] | None = None,
    output_keep: Literal["head", "tail"] = "head",
    results: bool = False,
    figures: bool = False,
    determinism: Determinism | None = None,
) -> Completed:
    """Run the program named `program` with `args` in a sandbox, asynchronously, without holding
    worker threads across awaits."""
    params = _run.call_params(locals())
    exec_arg = params.pop("executor")
    return await _run_async_impl(params, exec_arg)


from wasiverse._wasm_run import run_wasm as run_wasm  # noqa: E402,F401
from wasiverse._wasm_run import run_wasm_async as run_wasm_async  # noqa: E402,F401
