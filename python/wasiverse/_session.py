"""A `Session`: one program kept alive across turns in wasiverse.

Wasiverse opens the session, runs each turn and ends it, and it alone says what the session is
doing: a second turn, a snapshot too early, a session past its idle time or its lifetime, each
is its answer. Python keeps the caller's mounts, host and tools, which `_drive` answers turn by
turn; `run_async` holds no worker thread across an await.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import os
import threading
import weakref
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from wasiverse import _door_tools, _drive, _run, _validate
from wasiverse._process import process, translate_native_error
from wasiverse._snapshot import Snapshot
from wasiverse._types import (
    _UNSET,
    Completed,
    Determinism,
    Grant,
    Mount,
    OutputChunk,
    OutputFeed,
    SessionEnd,
    SessionEnded,
    ShutdownOutcome,
    _check_count,
    _check_seconds,
    _check_text,
)
from wasiverse.tools import Tool, ToolCall


def _finalize_door_session(owner_pid: int, native: Any, tool_loop: Any, dispatcher: Any) -> None:
    """Close a session the caller dropped unclosed; a forked child lets its copy go unrun."""
    try:
        if os.getpid() != owner_pid:
            native.forget()
        else:
            # No turn of the session can be under way, so one left waiting gives up its event.
            # It ends here, before the bytes staged for the program's open files are let go of.
            native.abandon()
            if tool_loop is not None:
                tool_loop.close()
            dispatcher.end()
    except Exception:
        pass


@dataclasses.dataclass(frozen=True)
class _DoorRoot:
    """A session's private root that wasiverse made; it goes with the native session."""

    path: Path


def _noop() -> None:
    return None


class _TurnCancel(threading.Event):
    """Per-turn cancel event triggered by either `Session.close()` or the caller's `cancel`."""

    def __init__(self, user: threading.Event | None) -> None:
        super().__init__()
        self._user = user

    def is_set(self) -> bool:
        return super().is_set() or (self._user is not None and self._user.is_set())

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._user is None:
            return super().wait(timeout)
        if timeout is None:
            while not self.is_set():
                super().wait(0.01)
            return True
        return super().wait(timeout) or self._user.is_set()


def _session_bounds(p: Mapping[str, Any]) -> dict[str, float | None]:
    """The session's idle, lifetime and shutdown bounds the call names, each seconds. One it
    omits is not here: wasiverse fills it in, and says which values a bound may take."""
    named: dict[str, float | None] = {}
    for key in ("idle_timeout_s", "lifetime_s"):
        if p[key] is not _UNSET:
            named[key] = _check_seconds(key, p[key])
    if p["shutdown_timeout_s"] is not _UNSET:
        named["shutdown_timeout_s"] = _check_seconds(
            "shutdown_timeout_s", p["shutdown_timeout_s"], allow_none=False
        )
    return named


class Session:
    """A sandboxed program kept alive across turns, with no stack held between them.

    `program` names a catalog program whose manifest entry says it has sessions."""

    def __init__(
        self,
        program: str,
        *,
        root: str | os.PathLike[str] | bool | None = False,
        grants: Iterable[Grant] = (),
        mounts: Iterable[Mount] = (),
        import_path: Iterable[str] = (),
        local_imports: bool = False,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        on_host_call: Callable[[bytes], bytes | bytearray | memoryview] | None = None,
        snapshot: Snapshot | None = None,
        max_fuel: int | None = None,
        timeout_s: float | None = _UNSET,
        max_memory_bytes: int | None = _UNSET,
        max_output_bytes: int | None = _UNSET,
        max_file_calls: int | None = _UNSET,
        tools: Iterable[Tool | Callable[..., Any]] | None = None,
        gate: Callable[[ToolCall], Any] | None = None,
        max_tool_requests: int | None = _UNSET,
        max_host_call_bytes: int | None = _UNSET,
        max_tool_request_bytes: int | None = _UNSET,
        max_open_files: int | None = _UNSET,
        max_staged_bytes: int | None = None,
        idle_timeout_s: float | None = _UNSET,
        lifetime_s: float | None = _UNSET,
        shutdown_timeout_s: float = _UNSET,
        results: bool = False,
        figures: bool = False,
        determinism: Determinism | None = None,
    ) -> None:
        params = dict(locals())
        params.pop("self")
        self._init_from_params(_run.call_params(params))

    def _init_fields(self) -> None:
        """The session's state before it opens."""
        self._owner_pid = os.getpid()
        self._tools: tuple[Tool, ...] | None = None
        self._results_mode: str | None = None
        # The native session, until a close or a forked child lets go of it; then `_let_go_of`
        # keeps why it ended and how its shutdown went, the last answers it gave.
        self._native: Any = None
        self._last_answers: tuple[SessionEnd | None, ShutdownOutcome | None] = (None, None)
        self._private_root: _DoorRoot | None = None
        self._root_finalizer: weakref.finalize[Any, Any] | None = None
        self._tool_loop: Any = None
        # The cancel event of the turn under way, which a close sets so that a wait in Python
        # on the turn's gate or tool ends. It is a reference, not a claim on the session.
        self._active_turn_cancel: _TurnCancel | None = None

    def _init_from_params(self, p: Mapping[str, Any]) -> None:
        self._init_fields()
        # Each argument is checked for its kind here. The front door then refuses, as the session
        # opens and before any work, a name it does not hold, a program without sessions, and
        # every value it does not allow.
        self._argv0 = _validate._check_program(p["program"], entry="Session")
        self._local_imports = _validate._check_local_imports(p["local_imports"])
        checked_root = _validate._check_root(p["root"])
        checked_grants = _validate._check_grants(p["grants"])
        checked_mounts = _validate._check_mounts(p["mounts"])
        checked_import_path = _validate._check_import_path(p["import_path"])
        checked_env = _validate._check_env(p["env"])
        self._cwd = _validate._check_cwd(p["cwd"])
        host = _validate._check_sync_host(p["on_host_call"])
        checked_tools, checked_gate = _validate._check_tools(p["tools"], p["gate"])
        results_mode = _validate._check_results(p["results"], p["figures"])
        cl = _validate._check_limits(p)
        bounds = _session_bounds(p)
        self._tools, self._gate = checked_tools, checked_gate
        self._results_mode = results_mode
        self._open_at_front_door(
            _run.Layout(checked_root, checked_grants, checked_mounts),
            bounds,
            p,
            env=checked_env,
            host=host,
            import_path=checked_import_path,
            cl=cl,
        )

    def _open_at_front_door(
        self,
        layout: _run.Layout,
        bounds: Mapping[str, float | None],
        p: Mapping[str, Any],
        *,
        env: dict[str, str],
        host: Callable[[bytes], bytes | bytearray | memoryview] | None,
        import_path: tuple[str, ...],
        cl: Mapping[str, Any],
    ) -> None:
        """Open the session in wasiverse, which finds the program's files, lays out its
        folders and starts it. Only the caller's mounts and callbacks stay in Python."""
        from wasiverse._snapshot import Snapshot

        snapshot = p["snapshot"]
        determinism = p["determinism"]

        if not isinstance(snapshot, (bool, Snapshot)):
            raise TypeError(f"snapshot must be bool or Snapshot, not {type(snapshot).__name__}")
        opts = _run.options(
            layout=layout,
            env=env,
            cwd=self._cwd,
            stdin=b"",
            host=host is not None,
            on_output=None,
            output_keep="head",
            limits=cl,
            determinism=determinism,
            import_path=import_path,
            local_imports=self._local_imports,
            snapshot=snapshot._native if isinstance(snapshot, Snapshot) else None,
            tools=self._tools,
            gate=self._gate is not None,
            results_mode=self._results_mode,
        )
        opts.update(bounds)
        if self._tools is not None:
            self._tool_loop = _door_tools._ToolLoop()
        dispatcher = _run.dispatcher(layout.mounts, cl)
        door = _run.front_door(p)

        def serve(req: dict[str, Any]) -> dict[str, Any]:
            return dispatcher.handle_sync(0, req)

        self._dispatcher = dispatcher
        self._raw_host = host
        self._parent_sha = snapshot.origin.memory_sha256 if isinstance(snapshot, Snapshot) else None
        try:
            self._native = _run.open_session(door, self._argv0, opts, serve)
        except BaseException:
            self._close_tool_loop()
            raise
        root = self._native.private_root()
        self._private_root = None if root is None else _DoorRoot(Path(root))
        self._root_finalizer = weakref.finalize(
            self,
            _finalize_door_session,
            self._owner_pid,
            self._native,
            self._tool_loop,
            dispatcher,
        )
        process().register_session(self)

    def _close_tool_loop(self) -> None:
        # Taken first, then closed: a close on another thread may be letting the same loop go.
        tool_loop, self._tool_loop = self._tool_loop, None
        if tool_loop is not None:
            tool_loop.close()

    def _live(self) -> Any:
        """The native session, or `SessionEnded` once this handle let go of it."""
        native = self._native
        if native is None:
            raise SessionEnded(self._last_answers[0] or "closed")
        return native

    def _ended(self, native: Any) -> SessionEnd | None:
        """Why the session ended, or `None` while it lives. Each way of learning of an ending
        comes here, so whatever the ending, the tool loop and the bytes staged for the
        program's open files are let go of at once."""
        reason: SessionEnd | None = native.ended()
        if reason is not None:
            self._close_tool_loop()
            self._dispatcher.end()
        return reason

    def _after_call(self, native: Any) -> None:
        """Let go of what an ending leaves at the first call that finds the session ended."""
        self._ended(native)

    def _let_go_of(self, native: Any) -> None:
        """Once the session has ended, keep its last answers and let go of it and its private
        root; a session whose close is still under way on another thread is kept."""
        reason = self._ended(native)
        if reason is None:
            return
        self._last_answers = (reason, native.shutdown_outcome())
        finalizer, self._root_finalizer = self._root_finalizer, None
        if finalizer is not None:
            finalizer.detach()
        self._private_root = None
        self._native = None
        process().unregister_session(self)

    @property
    def ended_reason(self) -> SessionEnd | None:
        """Why the session ended, or `None` while it is open. Wasiverse ends a session past its
        idle time or its lifetime when it is read."""
        native = self._native
        if native is None:
            return self._last_answers[0]
        return self._ended(native)

    @property
    def shutdown_outcome(self) -> ShutdownOutcome | None:
        """How the program's own shutdown went once the session ended, or `None` before."""
        native = self._native
        if native is None:
            return self._last_answers[1]
        self._ended(native)
        outcome: ShutdownOutcome | None = native.shutdown_outcome()
        return outcome

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def snapshot(self) -> Snapshot:
        """Keep this live session's memory as a `Snapshot`, between turns."""
        from wasiverse._snapshot import Snapshot

        native = self._live()
        try:
            return Snapshot(native.snapshot())
        except BaseException as exc:
            raise translate_native_error(exc) from None
        finally:
            self._after_call(native)

    @staticmethod
    def _turn_limits(
        max_fuel: int | None, timeout_s: float | None, max_output_bytes: int | None
    ) -> dict[str, Any]:
        """The limits a turn names, each checked. One it omits is not here, and is then the
        session's; `None` lifts the session's limit for this turn."""
        named: dict[str, Any] = {}
        if max_fuel is not _UNSET:
            named["max_fuel"] = _check_count("max_fuel", max_fuel)
        if timeout_s is not _UNSET:
            named["timeout_s"] = _check_seconds("timeout_s", timeout_s)
        if max_output_bytes is not _UNSET:
            named["max_output_bytes"] = _check_count("max_output_bytes", max_output_bytes)
        return named

    def _validate_turn_args(
        self,
        *,
        code: str,
        max_fuel: int | None,
        timeout_s: float | None,
        max_output_bytes: int | None,
        stdin: bytes | bytearray | memoryview | None,
        on_output: Callable[[OutputChunk], object] | None,
        output_keep: Literal["head", "tail"],
        cancel: threading.Event | None,
        asynchronous: bool,
    ) -> tuple[
        bytes,
        bytes,
        Callable[[OutputChunk], object] | None,
        Literal["head", "tail"],
        dict[str, Any],
    ]:
        if cancel is not None and not isinstance(cancel, threading.Event):
            raise TypeError(f"cancel must be threading.Event or None, not {type(cancel).__name__}")
        checked_code = _check_text("code", code).encode("utf-8")
        checked_stdin = _validate._check_stdin(stdin)
        checked_on_output = _validate._check_on_output(on_output, asynchronous=asynchronous)
        checked_keep = _validate._check_output_keep(output_keep)
        named = self._turn_limits(max_fuel, timeout_s, max_output_bytes)
        return checked_code, checked_stdin, checked_on_output, checked_keep, named

    def _door_turn(
        self,
        code: str,
        max_fuel: int | None,
        timeout_s: float | None,
        max_output_bytes: int | None,
        stdin: bytes | bytearray | memoryview | None,
        on_output: Callable[[OutputChunk], object] | None,
        output_keep: Literal["head", "tail"],
        cancel: threading.Event | None,
        asynchronous: bool,
    ) -> tuple[Any, _drive.Answers, _TurnCancel, OutputFeed | None]:
        """Check a turn's arguments and begin the turn in wasiverse, which refuses it while the
        session does something else. The session's tools answer the turn's calls within the
        turn's bounds."""
        checked_code, checked_stdin, checked_on_output, keep, named = self._validate_turn_args(
            code=code,
            max_fuel=max_fuel,
            timeout_s=timeout_s,
            max_output_bytes=max_output_bytes,
            stdin=stdin,
            on_output=on_output,
            output_keep=output_keep,
            cancel=cancel,
            asynchronous=asynchronous,
        )
        turn_cancel = _TurnCancel(cancel)
        native = self._live()
        feed = checked_on_output if isinstance(checked_on_output, OutputFeed) else None
        opts = {
            **named,
            "stdin": checked_stdin,
            "output_keep": keep,
            "stream": checked_on_output is not None,
        }
        try:
            if feed is not None:
                feed._claim()
            native.start(checked_code.decode("utf-8"), opts)
        except BaseException as exc:
            if feed is not None:
                feed._end()
            self._after_call(native)
            raise translate_native_error(exc) from None
        # The turn is this thread's now: a close finds its cancel. A close that came before the
        # reference was set has ended the session; its cancel is set here instead.
        self._active_turn_cancel = turn_cancel
        if native.ended() is not None:
            turn_cancel.set()
        tools = None
        if self._tools is not None:
            tools = _door_tools.DoorTools(
                self._tools,
                self._gate,
                cancel=turn_cancel,
                tool_loop=self._tool_loop,
            )
        answers = _drive.Answers(
            dispatcher=self._dispatcher,
            host=self._raw_host,
            on_output=checked_on_output,
            tools=tools,
        )
        return native, answers, turn_cancel, feed

    def _turn_ended(self, turn: tuple[Any, _drive.Answers, _TurnCancel, OutputFeed | None]) -> None:
        native, answers, turn_cancel, feed = turn
        answers.close()
        if feed is not None:
            feed._end()
        if self._active_turn_cancel is turn_cancel:
            self._active_turn_cancel = None
        self._after_call(native)

    def _door_finish(
        self,
        turn: tuple[Any, _drive.Answers, _TurnCancel, OutputFeed | None],
        drive: Callable[[], dict[str, Any]],
    ) -> Completed:
        """Drive the turn to its end. A turn that raised is ended with the session, by a close,
        so no turn is left waiting in it for an answer that will not come; a session that
        wasiverse ended keeps wasiverse's reason, such as the line of a program that could not
        enter its working folder before the first turn ran."""
        try:
            out = drive()
        except BaseException as exc:
            self._door_abort(turn, exc)
            raise
        self._turn_ended(turn)
        return _run.completed(out)

    def _door_abort(
        self,
        turn: tuple[Any, _drive.Answers, _TurnCancel, OutputFeed | None],
        exc: BaseException,
    ) -> None:
        """End a turn that raised `exc`, and the session with it; an error of wasiverse's, such
        as the end of a session another thread closed, is raised as the library's own. A turn's
        event is always either answered or abandoned by the thread that holds it, and the driver
        that raised answers it no more, so this thread gives it up."""
        self._turn_ended(turn)
        try:
            turn[0].abandon()
            self._let_go_of(turn[0])
        except Exception:
            self._close_tool_loop()
        # No local holds the error raised here, so its traceback makes no cycle that would keep
        # the session, and its private root, after the caller lets the error go.
        if translate_native_error(exc) is not exc:
            raise translate_native_error(exc) from None

    def run(
        self,
        code: str,
        *,
        max_fuel: int | None = _UNSET,
        timeout_s: float | None = _UNSET,
        max_output_bytes: int | None = _UNSET,
        cancel: threading.Event | None = None,
        stdin: bytes | bytearray | memoryview | None = None,
        on_output: Callable[[OutputChunk], object] | None = None,
        output_keep: Literal["head", "tail"] = "head",
    ) -> Completed:
        """Execute one turn synchronously in this persistent session."""
        if cancel is not None and not isinstance(cancel, threading.Event):
            raise TypeError(f"cancel must be threading.Event or None, not {type(cancel).__name__}")
        if cancel is not None and cancel.is_set():
            self._validate_turn_args(
                code=code,
                max_fuel=max_fuel,
                timeout_s=timeout_s,
                max_output_bytes=max_output_bytes,
                stdin=stdin,
                on_output=on_output,
                output_keep=output_keep,
                cancel=cancel,
                asynchronous=False,
            )
            # Not started, so wasiverse is asked only whether the session has ended.
            native = self._live()
            reason = native.ended()
            if reason is not None:
                self._close_tool_loop()
                raise SessionEnded(reason)
            return Completed(
                exit_code=None,
                stdout=b"",
                stderr=b"",
                stopped="cancelled",
                fuel_used=None,
                snapshot_memory_sha256=self._parent_sha,
            )
        turn = self._door_turn(
            code,
            max_fuel,
            timeout_s,
            max_output_bytes,
            stdin,
            on_output,
            output_keep,
            cancel,
            False,
        )
        return self._door_finish(turn, lambda: _drive.drive_sync(*turn[:2], cancel=turn[2]))

    async def run_async(
        self,
        code: str,
        *,
        max_fuel: int | None = _UNSET,
        timeout_s: float | None = _UNSET,
        max_output_bytes: int | None = _UNSET,
        executor: concurrent.futures.Executor | None = None,
        stdin: bytes | bytearray | memoryview | None = None,
        on_output: Callable[[OutputChunk], object] | None = None,
        output_keep: Literal["head", "tail"] = "head",
    ) -> Completed:
        """Execute one session turn asynchronously without holding worker threads across awaits."""
        loop = asyncio.get_running_loop()
        self._validate_turn_args(
            code=code,
            max_fuel=max_fuel,
            timeout_s=timeout_s,
            max_output_bytes=max_output_bytes,
            stdin=stdin,
            on_output=on_output,
            output_keep=output_keep,
            cancel=None,
            asynchronous=True,
        )
        if executor is not None:
            await loop.run_in_executor(executor, _noop)
        turn = self._door_turn(
            code, max_fuel, timeout_s, max_output_bytes, stdin, on_output, output_keep, None, True
        )
        try:
            out = await _drive.drive_async(*turn[:2], executor=executor)
        except BaseException as exc:
            self._door_abort(turn, exc)
            raise
        return self._door_finish(turn, lambda: out)

    def close(self) -> None:
        """Close the session, running the program's own shutdown. A turn under way is cancelled
        and the session ends `closed`: wasiverse waits for a step in flight, and a turn that
        waits on the caller's gate or tool ends at once, its wait in Python with it. The
        shutdown calls no tool, gate, or host function of the caller's."""
        native = self._native
        if native is None:
            return
        if os.getpid() != self._owner_pid:
            # A forked child's copy belongs to the parent: nothing of it runs here.
            finalizer, self._root_finalizer = self._root_finalizer, None
            if finalizer is not None:
                finalizer.detach()
            self._last_answers = ("closed", "skipped")
            native.forget()
            self._native = None
            self._private_root = None
            return
        active = self._active_turn_cancel
        if active is not None:
            active.set()
        native.close()
        active = self._active_turn_cancel
        if active is not None:
            active.set()
        self._let_go_of(native)


def open_session(
    program: str,
    *,
    root: str | os.PathLike[str] | bool | None = False,
    grants: Iterable[Grant] = (),
    mounts: Iterable[Mount] = (),
    import_path: Iterable[str] = (),
    local_imports: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    on_host_call: Callable[[bytes], bytes | bytearray | memoryview] | None = None,
    snapshot: Snapshot | None = None,
    max_fuel: int | None = None,
    timeout_s: float | None = _UNSET,
    max_memory_bytes: int | None = _UNSET,
    max_output_bytes: int | None = _UNSET,
    max_file_calls: int | None = _UNSET,
    tools: Iterable[Tool | Callable[..., Any]] | None = None,
    gate: Callable[[ToolCall], Any] | None = None,
    max_tool_requests: int | None = _UNSET,
    max_host_call_bytes: int | None = _UNSET,
    max_tool_request_bytes: int | None = _UNSET,
    max_open_files: int | None = _UNSET,
    max_staged_bytes: int | None = None,
    idle_timeout_s: float | None = _UNSET,
    lifetime_s: float | None = _UNSET,
    shutdown_timeout_s: float = _UNSET,
    results: bool = False,
    figures: bool = False,
    determinism: Determinism | None = None,
) -> Session:
    """Open a session of the catalog program `program`: one interpreter kept alive across
    turns. It works with `with`, which closes it."""
    return Session(
        program,
        root=root,
        grants=grants,
        mounts=mounts,
        import_path=import_path,
        local_imports=local_imports,
        env=env,
        cwd=cwd,
        on_host_call=on_host_call,
        snapshot=snapshot,
        max_fuel=max_fuel,
        timeout_s=timeout_s,
        max_memory_bytes=max_memory_bytes,
        max_output_bytes=max_output_bytes,
        max_file_calls=max_file_calls,
        tools=tools,
        gate=gate,
        max_tool_requests=max_tool_requests,
        max_host_call_bytes=max_host_call_bytes,
        max_tool_request_bytes=max_tool_request_bytes,
        max_open_files=max_open_files,
        max_staged_bytes=max_staged_bytes,
        idle_timeout_s=idle_timeout_s,
        lifetime_s=lifetime_s,
        shutdown_timeout_s=shutdown_timeout_s,
        results=results,
        figures=figures,
        determinism=determinism,
    )
