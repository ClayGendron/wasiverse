"""A run of a catalog program through wasiverse.

Python checks the caller's arguments and turns them into wasiverse's options; wasiverse
finds the program in the store, prepares it, and runs it. The loop in `_drive` answers the events
that need the caller's code. What a run returns becomes a `Completed`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import os
import types
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from wasiverse import _artifacts, _door_tools, _drive, _mounts
from wasiverse._process import _ShuttingDown, process, translate_native_error
from wasiverse._types import (
    Completed,
    Determinism,
    Display,
    Errno,
    FileFault,
    FileRecord,
    Grant,
    MemorySource,
    Mount,
    OutputChunk,
    OutputFeed,
    RefusedWrite,
)
from wasiverse._validate import (
    _check_argv,
    _check_cwd,
    _check_env,
    _check_grants,
    _check_import_path,
    _check_limits,
    _check_local_imports,
    _check_mounts,
    _check_on_output,
    _check_output_keep,
    _check_program,
    _check_results,
    _check_root,
    _check_stdin,
    _check_sync_host,
    _check_sync_providers,
    _check_tools,
    _claim_output_feed,
)

if TYPE_CHECKING:
    from wasiverse.tools import Tool, ToolCall


@dataclass(frozen=True)
class Layout:
    """Where a run's files come from: its root, the host's folders, and the caller's mounts."""

    root: str | bool | None
    grants: tuple[Grant, ...]
    mounts: tuple[Mount, ...]


def options(
    *,
    layout: Layout,
    env: dict[str, str],
    cwd: str | None,
    stdin: bytes,
    host: bool,
    on_output: Callable[[OutputChunk], object] | None,
    output_keep: str,
    limits: Mapping[str, Any],
    determinism: Determinism | None,
    import_path: tuple[str, ...] = (),
    local_imports: bool = False,
    snapshot: Any = None,
    tools: tuple[Tool, ...] | None = None,
    gate: bool = False,
    results_mode: str | None = None,
) -> dict[str, Any]:
    """Wasiverse's options for a run, from the caller's checked arguments. `limits` holds
    only the limits the caller named; wasiverse fills in each of the others."""
    det = determinism
    return {
        "env": env,
        "stdin": stdin,
        "grants": [(str(g.host_path), g.sandbox_path, g.writable) for g in layout.grants],
        "mounts": [(m.sandbox_path, m.writable, _held_files(m)) for m in layout.mounts],
        "root": layout.root if isinstance(layout.root, str) else None,
        "root_private": layout.root is None,
        "cwd": cwd,
        "import_path": list(import_path),
        "local_imports": local_imports,
        **limits,
        "output_keep": output_keep,
        "on_host_call": host,
        "stream": on_output is not None,
        "determinism": None
        if det is None
        else {
            "seed": det.seed,
            "realtime_start_ns": det.realtime_start_ns,
            "monotonic_start_ns": det.monotonic_start_ns,
            "tick_per_call_ns": det.tick_per_call_ns,
            "advance_on_poll_sleep": det.advance_on_poll_sleep,
            "sort_readdir": det.sort_readdir,
            "normalize_filestat": det.normalize_filestat,
            "canonicalize_nans": det.canonicalize_nans,
        },
        "snapshot": snapshot,
        "tools": _door_tools.descriptors(tools),
        "gate": gate,
        "results": results_mode,
    }


def _held_files(mount: Mount) -> list[tuple[str, bytes]] | None:
    """The files of a mount held in memory, each folder's path ending in `/` with no bytes, as
    the engine takes them; None for a mount the caller's code serves."""
    source = mount.source
    if not isinstance(source, MemorySource):
        return None
    folders = [(f"{d.rstrip('/')}/", b"") for d in source.dirs]
    return [*folders, *source.files.items()]


class Place(NamedTuple):
    """Where a `Wasiverse` keeps its programs and its compiled modules; None is the default."""

    store: str | None = None
    cache_dir: str | os.PathLike[str] | None = None
    disable_cache: bool = False
    pooling: bool = False
    trust_copied_cache: bool = False


def call_params(p: Mapping[str, Any], place: Place | None = None) -> dict[str, Any]:
    """A public call's arguments as the layers below read them: where its programs are, and its
    snapshot, if any, or the program's own start."""
    from wasiverse._snapshot import Snapshot

    q = dict(p)
    if "snapshot" in q:
        snap = q["snapshot"]
        if snap is not None and not isinstance(snap, Snapshot):
            raise TypeError(f"snapshot must be a Snapshot or None, not {type(snap).__name__}")
        q["snapshot"] = True if snap is None else snap
    where = place or Place()
    q["store"], q["cache_dir"] = where.store, where.cache_dir
    q["disable_cache"], q["pooling"] = where.disable_cache, where.pooling
    q["trust_copied_cache"] = where.trust_copied_cache
    return q


def front_door(p: Mapping[str, Any] | None) -> Any:
    """The process's wasiverse for this call's store, cache folder and pooling."""
    q: Mapping[str, Any] = {} if p is None else p
    return process().front_door(
        store=q.get("store"),
        cache_dir=_artifacts.resolve_cache_dir(q.get("cache_dir")),
        disable_cache=bool(q.get("disable_cache")),
        pooling=bool(q.get("pooling")),
        catalog=_artifacts.catalog_override(),
        trust_copied_cache=bool(q.get("trust_copied_cache")),
    )


def dispatcher(mounts: tuple[Mount, ...], limits: Mapping[str, Any]) -> _mounts._MountDispatcher:
    """The caller's mounts, ready to answer their file operations within the bytes they may hold
    together: `max_staged_bytes` when the caller named it, else the number wasiverse
    decides from the memory limit."""
    named = limits.get("max_staged_bytes")
    if named is not None:
        return _mounts._MountDispatcher(mounts, staging_limit=int(named))
    state = process()
    native = state.load_native()
    with state.native_call():
        staging = int(native.native_staged_bytes_limit(dict(limits)))
    return _mounts._MountDispatcher(mounts, staging_limit=staging)


def completed(out: Mapping[str, Any]) -> Completed:
    """The caller's `Completed` from what wasiverse returned."""
    value = out.get("value")
    return Completed(
        exit_code=out["exit_code"],
        stdout=bytes(out["stdout"]),
        stderr=bytes(out["stderr"]),
        stopped=out["stopped"],
        fuel_used=out["fuel_used"],
        truncated=tuple(out["truncated"]),
        files=file_record(out.get("file_record")),
        tools=_door_tools.record(out.get("tools")),
        snapshot_memory_sha256=out["snapshot_memory_sha256"],
        value=None if value is None else _display(value),
        displays=tuple(_display(d) for d in out.get("displays", ())),
        displays_truncated=bool(out.get("displays_truncated")),
        peak_memory_bytes=int(out["peak_memory_bytes"]),
    )


def file_record(raw: Mapping[str, Any] | None) -> FileRecord:
    """The file layer's record of a run or a turn, as Python's `FileRecord`."""
    if raw is None:
        return FileRecord()
    refused = []
    for mount, method, paths, errno_num, at, cause in raw.get("refused", ()):
        try:
            code = Errno(int(errno_num))
        except ValueError:
            code = Errno.EIO
        refused.append(RefusedWrite(mount, method, tuple(paths), code, at, cause))
    return FileRecord(
        calls=types.MappingProxyType(dict(raw.get("calls", {}))),
        faults=tuple(FileFault(*f) for f in raw.get("faults", ())),
        refused=tuple(refused),
        refused_total=int(raw.get("refused_total", 0)),
    )


def _display(raw: tuple[list[tuple[str, str | bytes]], list[str], int, int]) -> Display:
    """A display wasiverse kept, as Python's `Display`."""
    data, truncated, stdout_at, stderr_at = raw
    return Display(dict(data), tuple(truncated), stdout_at, stderr_at)


def open_session(door: Any, program: str, opts: dict[str, Any], serve: Any) -> Any:
    """Open a session in wasiverse: its WebAssembly file is loaded and its program started."""
    try:
        with process().native_call(compiling=True):
            return door.open_session(program, opts, serve)
    except BaseException as exc:
        raise translate_native_error(exc) from None


def make_snapshot(
    door: Any,
    program: str,
    source: tuple[str | None, list[str] | None, bool],
    opts: dict[str, Any],
    serve: Any,
    host: Any,
) -> Any:
    """Make a snapshot in wasiverse, from code, named packages, or every listed package."""
    code, packages, every = source
    state = process()
    native = state.load_native()
    with state.native_call():
        cancel = native.NativeCancel()
    try:
        with state.active_call(cancel):
            with state.native_call(compiling=True):
                return door.make_snapshot(
                    program,
                    code,
                    packages,
                    every,
                    opts,
                    serve,
                    host,
                    cancel,
                    state.mark_compile_done,
                )
    except BaseException as exc:
        raise translate_native_error(exc) from None


def _start_program(door: Any, program: str, argv: list[str], opts: dict[str, Any]) -> Any:
    with process().native_call(compiling=True):
        return door.start(program, argv, opts)


def _close_run(run: Any) -> None:
    try:
        with process().native_call(target=run):
            run.close()
    except _ShuttingDown:
        process().defer_drop(run)


@dataclass
class Call:
    """One call, checked: how to start its run, and the caller's code that answers it."""

    start: Callable[[], Any]
    answers: _drive.Answers
    feed: OutputFeed | None


def start(call: Call) -> Any:
    """Start the run on this thread; a failure ends the call's feed."""
    try:
        return call.start()
    except BaseException as exc:
        if call.feed is not None:
            call.feed._end()
        raise translate_native_error(exc) from None


def run_sync(call: Call, cancel: Any) -> Completed:
    run = start(call)
    try:
        out = _drive.drive_sync(run, call.answers, cancel=cancel)
        return completed(out)
    finally:
        call.answers.close()
        _close_run(run)


async def run_async(call: Call, executor: concurrent.futures.Executor | None) -> Completed:
    """Start the run on the executor, so a compile leaves the loop free, then drive it."""
    loop = asyncio.get_running_loop()
    pool = executor if executor is not None else process().get_executor()
    run: Any = None
    try:
        process().check_open()
        starting = loop.run_in_executor(pool, start, call)
        try:
            run = await asyncio.shield(starting)
        except asyncio.CancelledError:
            await _drive.drain(starting, None)
            if starting.done() and not starting.cancelled() and starting.exception() is None:
                _close_run(starting.result())
            raise
        out = await _drive.drive_async(run, call.answers, executor=executor)
        return completed(out)
    finally:
        call.answers.close()
        if run is not None:
            _close_run(run)
        if call.feed is not None:
            call.feed._end()


@dataclass(frozen=True)
class CheckedRun:
    """The arguments of one `run` or `run_async` call, checked on the calling thread."""

    program: str
    argv: tuple[str, ...]
    local_imports: bool
    layout: Layout
    import_path: tuple[str, ...]
    env: dict[str, str]
    cwd: str | None
    stdin: bytes
    host: Callable[[bytes], bytes | bytearray | memoryview] | None
    tools: tuple[Tool, ...] | None
    gate: Callable[[ToolCall], Any] | None
    results_mode: str | None
    on_output: Callable[[OutputChunk], object] | None
    output_keep: Literal["head", "tail"]
    limits: Mapping[str, Any]
    determinism: Determinism | None


def check_run(p: Mapping[str, Any], *, asynchronous: bool) -> CheckedRun:
    """Check that each argument is the kind of thing its option takes. Whether its value is
    allowed, for this program, is wasiverse's to say."""
    program = _check_program(p["program"], entry="run_async" if asynchronous else "run")
    checked_argv = _check_argv(p["args"])
    local = _check_local_imports(p["local_imports"])
    checked_root = _check_root(p["root"])
    checked_grants = _check_grants(p["grants"])
    checked_mounts = _check_mounts(p["mounts"])
    if not asynchronous:
        _check_sync_providers(checked_mounts, async_entry="run_async")
    checked_import_path = _check_import_path(p["import_path"])
    checked_env = _check_env(p["env"])
    checked_cwd = _check_cwd(p["cwd"])
    checked_stdin = _check_stdin(p["stdin"])
    host = _check_sync_host(p["on_host_call"])
    checked_tools, checked_gate = _check_tools(p["tools"], p["gate"])
    results_mode = _check_results(p["results"], p["figures"])
    return CheckedRun(
        program=program,
        argv=checked_argv,
        local_imports=local,
        layout=Layout(checked_root, checked_grants, checked_mounts),
        import_path=checked_import_path,
        env=checked_env,
        cwd=checked_cwd,
        stdin=checked_stdin,
        host=host,
        tools=checked_tools,
        gate=checked_gate,
        results_mode=results_mode,
        on_output=_check_on_output(p["on_output"], asynchronous=asynchronous),
        output_keep=_check_output_keep(p["output_keep"]),
        limits=_check_limits(p),
        determinism=p["determinism"],
    )


@contextlib.contextmanager
def ending_feed_on_failure(feed: OutputFeed | None) -> Iterator[None]:
    """End a feed this call claimed when the call fails before its run starts, so `follow` ends."""
    try:
        yield
    except BaseException:
        if feed is not None:
            feed._end()
        raise


def front_call(c: CheckedRun, p: Mapping[str, Any], *, asynchronous: bool = False) -> Call:
    """The call as wasiverse runs it. Wasiverse refuses, as the run starts and before
    any work, a name it does not hold and every value it does not allow."""
    from wasiverse._snapshot import Snapshot

    snapshot = p["snapshot"]
    if not isinstance(snapshot, (bool, Snapshot)):
        raise TypeError(f"snapshot must be bool or Snapshot, not {type(snapshot).__name__}")
    feed = _claim_output_feed(c.on_output)
    with ending_feed_on_failure(feed):
        door = front_door(p)
    opts = options(
        layout=c.layout,
        env=c.env,
        cwd=c.cwd,
        stdin=c.stdin,
        host=c.host is not None,
        on_output=c.on_output,
        output_keep=c.output_keep,
        limits=c.limits,
        determinism=c.determinism,
        import_path=c.import_path,
        local_imports=c.local_imports,
        snapshot=snapshot._native if isinstance(snapshot, Snapshot) else None,
        tools=c.tools,
        gate=c.gate is not None,
        results_mode=c.results_mode,
    )
    tools = None
    if c.tools is not None:
        tools = _door_tools.DoorTools(
            c.tools,
            c.gate,
            cancel=p.get("cancel"),
        )
    answers = _drive.Answers(
        dispatcher=dispatcher(c.layout.mounts, c.limits),
        host=c.host,
        on_output=c.on_output,
        tools=tools,
    )
    return Call(
        start=lambda: _start_program(door, c.program, list(c.argv), opts),
        answers=answers,
        feed=feed,
    )
