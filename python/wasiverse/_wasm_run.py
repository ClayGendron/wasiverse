"""A WebAssembly file of the caller's own (`run_wasm`, `run_wasm_async`) through wasiverse.

Both entries check every argument on the calling thread first. The synchronous entry then reads
the module and starts it in wasiverse on that thread, which checks its imports and compiles
it; the async entry does the same work on the executor, so the event loop serves other callers
meanwhile, and then drives the run on the loop.
"""

from __future__ import annotations

import concurrent.futures
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from wasiverse import _door_tools, _drive, _run
from wasiverse._types import (
    _UNSET,
    Completed,
    Determinism,
    Grant,
    Mount,
    OutputChunk,
    OutputFeed,
)
from wasiverse._validate import (
    _check_argv,
    _check_cwd,
    _check_entrypoint,
    _check_env,
    _check_grants,
    _check_limits,
    _check_mounts,
    _check_on_output,
    _check_output_keep,
    _check_root,
    _check_stdin,
    _check_sync_host,
    _check_sync_providers,
    _check_wasm_source,
    _claim_output_feed,
)

if TYPE_CHECKING:
    from wasiverse.tools import Tool, ToolCall


@dataclass(frozen=True)
class _WasmCall:
    """The checked arguments of one `run_wasm` or `run_wasm_async` call."""

    argv: tuple[str, ...]
    entrypoint: str
    wasm: bytes | str
    allow_host_call: bool
    root: str | bool | None
    grants: tuple[Grant, ...]
    mounts: tuple[Mount, ...]
    env: dict[str, str]
    cwd: str | None
    stdin: bytes
    host: Callable[[bytes], bytes | bytearray | memoryview] | None
    on_output: Callable[[OutputChunk], object] | None
    output_keep: Literal["head", "tail"]
    limits: Mapping[str, Any]
    determinism: Determinism | None


def _check_wasm_call(p: Mapping[str, Any], *, asynchronous: bool) -> _WasmCall:
    """Check every argument on the calling thread, before anything is read, compiled or started.

    A synchronous call also refuses a provider method it could never await. Last, an `OutputFeed`
    is claimed, so a reused one is refused here too. Wasiverse refuses each value it does
    not allow before it compiles the file; a path that does not exist, and an entrypoint the
    file does not export, are found by the work that follows.
    """

    argv = _check_argv(p["args"])
    entrypoint = _check_entrypoint(p["entrypoint"])
    wasm = _check_wasm_source(p["wasm"])
    allow_host_call = p["allow_host_call"]
    if type(allow_host_call) is not bool:
        raise TypeError(f"allow_host_call must be a bool, not {type(allow_host_call).__name__}")
    root = _check_root(p["root"])
    grants = _check_grants(p["grants"])
    mounts = _check_mounts(p["mounts"])
    if not asynchronous:
        _check_sync_providers(mounts, async_entry="run_wasm_async")
    env = _check_env(p["env"])
    cwd = _check_cwd(p["cwd"])
    call = _WasmCall(
        argv=argv,
        entrypoint=entrypoint,
        wasm=wasm,
        allow_host_call=allow_host_call,
        root=root,
        grants=grants,
        mounts=mounts,
        env=env,
        cwd=cwd,
        stdin=_check_stdin(p["stdin"]),
        host=_check_sync_host(p["on_host_call"]),
        on_output=_check_on_output(p["on_output"], asynchronous=asynchronous),
        output_keep=_check_output_keep(p["output_keep"]),
        limits=_check_limits(p),
        determinism=p["determinism"],
    )
    _claim_output_feed(call.on_output)
    return call


def _load_wasm_bytes(wasm: bytes | str) -> bytes:
    if isinstance(wasm, bytes):
        return wasm
    # A terminal the path names must not become this process's own.
    no_terminal = getattr(os, "O_NOCTTY", 0)
    with open(wasm, "rb", opener=lambda path, flags: os.open(path, flags | no_terminal)) as f:
        return f.read()


def _start_wasm(door: Any, call: _WasmCall, opts: dict[str, Any]) -> Any:
    """Read the WebAssembly file and start it in wasiverse, which checks its imports and compiles
    it: the work that grows with the file."""
    return door.start_wasm(_load_wasm_bytes(call.wasm), list(call.argv), opts)


def wasm_call(
    call: _WasmCall,
    p: Mapping[str, Any],
    *,
    tools: tuple[Tool, ...] | None = None,
    gate: Callable[[ToolCall], Any] | None = None,
    asynchronous: bool = False,
) -> _run.Call:
    """The checked call as wasiverse runs it. Tools are for a harness that serves them to
    a module of its own; the public entries take none."""
    door = _run.front_door(p)
    opts = _run.options(
        layout=_run.Layout(call.root, call.grants, call.mounts),
        env=call.env,
        cwd=call.cwd,
        stdin=call.stdin,
        host=call.host is not None,
        on_output=call.on_output,
        output_keep=call.output_keep,
        limits=call.limits,
        determinism=call.determinism,
        tools=tools,
        gate=gate is not None,
    )
    opts["entrypoint"] = call.entrypoint
    opts["allow_host_call"] = call.allow_host_call
    served = None
    if tools is not None:
        served = _door_tools.DoorTools(
            tools,
            gate,
            cancel=p.get("cancel"),
        )
    answers = _drive.Answers(
        dispatcher=_run.dispatcher(call.mounts, call.limits),
        host=call.host,
        on_output=call.on_output,
        tools=served,
    )
    feed = call.on_output if isinstance(call.on_output, OutputFeed) else None
    return _run.Call(start=lambda: _start_wasm(door, call, opts), answers=answers, feed=feed)


def _run_wasm_impl(p: Mapping[str, Any]) -> Completed:
    call = _check_wasm_call(p, asynchronous=False)
    return _run.run_sync(wasm_call(call, p), p["cancel"])


async def _run_wasm_async_impl(
    p: Mapping[str, Any], executor: concurrent.futures.Executor | None
) -> Completed:
    """Check on the loop, then read, compile and start the file on the executor, so the loop
    serves other callers meanwhile. A cancel during that work waits for it, then closes the run
    unstepped: no worker outlives the cancelled call."""
    call = _check_wasm_call(p, asynchronous=True)
    return await _run.run_async(wasm_call(call, p, asynchronous=True), executor)


def run_wasm(
    wasm: bytes | bytearray | memoryview | str | os.PathLike[str],
    args: Iterable[str] = (),
    *,
    entrypoint: str = "command",
    root: str | os.PathLike[str] | bool | None = False,
    grants: Iterable[Grant] = (),
    mounts: Iterable[Mount] = (),
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    stdin: bytes | bytearray | memoryview | None = None,
    on_host_call: Callable[[bytes], bytes | bytearray | memoryview] | None = None,
    allow_host_call: bool = False,
    max_fuel: int | None = None,
    timeout_s: float | None = _UNSET,
    max_memory_bytes: int | None = _UNSET,
    max_output_bytes: int | None = _UNSET,
    cancel: threading.Event | None = None,
    max_file_calls: int | None = _UNSET,
    max_host_call_bytes: int | None = _UNSET,
    max_open_files: int | None = _UNSET,
    max_staged_bytes: int | None = None,
    on_output: Callable[[OutputChunk], object] | None = None,
    output_keep: Literal["head", "tail"] = "head",
    determinism: Determinism | None = None,
    max_wasm_bytes: int | None = _UNSET,
    max_wasm_function_cost: int | None = _UNSET,
) -> Completed:
    """Compile and run a WebAssembly file of your own, from its bytes or a path.

    The file is trusted to compile. Compiling comes before the run, and the time limit, the memory
    limit, and a cancel do not stop it. `max_wasm_bytes` and `max_wasm_function_cost` refuse a
    file before it is compiled. The second is an estimate of what one function costs to compile,
    computed from its shape, whose formula may change between releases. The time the compile
    took counts against `timeout_s`. Once compiled, the program runs under every limit. The
    compiled module is kept in this process's memory, never on disk."""
    return _run_wasm_impl(locals())


async def run_wasm_async(
    wasm: bytes | bytearray | memoryview | str | os.PathLike[str],
    args: Iterable[str] = (),
    *,
    entrypoint: str = "command",
    root: str | os.PathLike[str] | bool | None = False,
    grants: Iterable[Grant] = (),
    mounts: Iterable[Mount] = (),
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    stdin: bytes | bytearray | memoryview | None = None,
    on_host_call: Callable[[bytes], bytes | bytearray | memoryview] | None = None,
    allow_host_call: bool = False,
    max_fuel: int | None = None,
    timeout_s: float | None = _UNSET,
    max_memory_bytes: int | None = _UNSET,
    max_output_bytes: int | None = _UNSET,
    executor: concurrent.futures.Executor | None = None,
    max_file_calls: int | None = _UNSET,
    max_host_call_bytes: int | None = _UNSET,
    max_open_files: int | None = _UNSET,
    max_staged_bytes: int | None = None,
    on_output: Callable[[OutputChunk], object] | None = None,
    output_keep: Literal["head", "tail"] = "head",
    determinism: Determinism | None = None,
    max_wasm_bytes: int | None = _UNSET,
    max_wasm_function_cost: int | None = _UNSET,
) -> Completed:
    """Run `run_wasm`'s file asynchronously: read and compile it on the executor, then drive it
    on the loop. Mount providers may be sync or async; cancelling the task ends the program."""
    params = dict(locals())
    exec_arg = params.pop("executor")
    return await _run_wasm_async_impl(params, exec_arg)
