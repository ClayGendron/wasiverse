"""A `Session`: one program kept alive across turns in wasiverse.

Wasiverse opens the session, runs each turn and ends it, and it alone says what the session is
doing: a second turn, a snapshot too early, a session past its idle time or its lifetime, each
is its answer. Python keeps the caller's mounts, host and tools, which `_drive` answers turn by
turn; `run_async` holds no worker thread across an await.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import dataclasses
import functools
import os
import threading
import warnings
import weakref
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from wasiverse import _door_tools, _drive, _run, _validate
from wasiverse._process import hurry, process, translate_native_error
from wasiverse._snapshot import Snapshot
from wasiverse._types import (
    _UNSET,
    Completed,
    Determinism,
    FileRecord,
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
            # A turn's driver gives its event up itself before it lets the session go, so this
            # is for a driver that one day does not, and leaves no event unanswered then.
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


def _failures(record: FileRecord) -> list[str]:
    """What went wrong on the caller's mounts in a shutdown, a line each: the faults, and the
    writes refused where the program could no longer answer for them."""
    lost = [f"{f.method} {f.path}: {f.error}" for f in record.faults]
    for r in record.refused:
        if r.at != "call" and r.cause != "fault":
            lost.append(f"{r.method} {' '.join(r.paths)}: {r.errno.name}, {r.cause}")
    return lost


def _noop() -> None:
    return None


class _TurnCancel(threading.Event):
    """Per-turn cancel event triggered by either `Session.close()` or the caller's `cancel`."""

    def __init__(self, user: threading.Event | None) -> None:
        super().__init__()
        self._user = user
        # What tells the loop of an async turn that the turn was stopped.
        self.tell_loop: Callable[[], object] | None = None

    def hurry(self) -> None:
        """Let the step of a stopped turn wait for no place. A close may run in a signal's
        handler or as an object is collected, on a thread that is inside the pool and holds its
        lock. So the turn's loop does it, which takes no lock to be told. A closed loop has no
        turn left to hurry."""
        tell_loop = self.tell_loop
        if tell_loop is not None:
            with contextlib.suppress(RuntimeError):
                tell_loop()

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


class _CancelPass:
    """The caller's `cancel` of the blocking turn under way, for the file calls the session's
    mounts answer inside one step, as a quit's shutdown makes them. One set inside such a call
    is passed to the engine before the next call, as the drive loop passes one set between
    steps, so the files not yet handed over are closed with no commit."""

    def __init__(self) -> None:
        self._armed: tuple[threading.Event, Any] | None = None

    def arm(self, cancel: threading.Event | None, native: Any) -> None:
        self._armed = None if cancel is None else (cancel, native)

    def disarm(self) -> None:
        self._armed = None

    def after_call(self) -> None:
        armed = self._armed
        if armed is not None and armed[0].is_set():
            armed[1].cancel()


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

    `open_session()` and `Wasiverse.open_session()` open one. It cannot be made directly."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise TypeError(
            "Session cannot be made directly: open one with open_session() or "
            "Wasiverse.open_session()"
        )

    @classmethod
    def _open(cls, params: Mapping[str, Any]) -> Session:
        """Open a session from the checked arguments of `open_session`."""
        session = cls.__new__(cls)
        session._init_from_params(params)
        return session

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
        # The caller's `cancel` of a blocking turn, for the file calls answered inside a step.
        self._cancel_pass = _CancelPass()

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
        self._place = _run.place_of(p)

        passing = _CancelPass()

        def serve(req: dict[str, Any]) -> dict[str, Any]:
            reply = dispatcher.serve_beside_a_turn(req)
            try:
                passing.after_call()
            except BaseException:
                dispatcher.let_go_of(req, reply)
                raise
            return reply

        self._cancel_pass = passing
        self._dispatcher = dispatcher
        self._raw_host = host
        try:
            self._native = _run.open_session(door, self._argv0, opts, serve)
        except BaseException:
            self._close_tool_loop()
            raise
        if dispatcher.holds_files:
            self._native.at_timed_end(dispatcher.end)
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
        # The process's own exit closes the sessions, once it has stopped the turns.
        self._root_finalizer.atexit = False  # type: ignore[misc]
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
        self._close()

    def snapshot(self) -> Snapshot:
        """Keep this live session's memory as a `Snapshot`, between turns."""
        from wasiverse._snapshot import Snapshot

        native = self._live()
        try:
            return Snapshot._of(native.snapshot(), self._place)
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
        self._cancel_pass.arm(cancel, native)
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
        self._cancel_pass.disarm()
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
            try:
                self._door_abort(turn, exc)
            finally:
                # A signal's handler can raise at the entry of a function of Python's, so the
                # turn is left here too, through none. A session left already stays as it is.
                try:
                    turn[0].leave()
                except Exception:
                    pass
            raise
        self._turn_ended(turn)
        return _run.completed(out)

    async def _leave_async(self, native: Any, executor: concurrent.futures.Executor | None) -> None:
        """Leave the turn as `_door_abort` does, with each close of a provider that serves by handle
        made on this loop, so one that is `async def` is awaited."""
        if not self._dispatcher.serves_handles:
            return
        try:
            pool = executor if executor is not None else process().get_executor()
            await self._dispatcher.leave_async(native.leave, pool)
        except RuntimeError:
            # Python is exiting and starts no more threads either: `_door_abort` does it all.
            pass

    def _door_abort(
        self,
        turn: tuple[Any, _drive.Answers, _TurnCancel, OutputFeed | None],
        exc: BaseException,
    ) -> None:
        """End a turn that raised `exc`, and the session with it; an error of wasiverse's, such
        as the end of a session another thread closed, is raised as the library's own. A turn's
        event is always either answered or abandoned by the thread that holds it, and the driver
        that raised answers it no more, so this thread gives it up. A turn that ended in the
        step the cancel or the interrupt waited for gave no result to the caller, so the session
        ends with no shutdown, which would write after the caller left."""
        native = turn[0]
        try:
            self._turn_ended(turn)
        finally:
            try:
                native.leave()
                self._let_go_of(native)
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
        """Execute one turn synchronously in this persistent session.

        Setting `cancel` stops the turn and ends the session, with the ending `cancelled`. An
        event already set when the turn starts does the same before any code runs.
        """
        if cancel is not None and not isinstance(cancel, threading.Event):
            raise TypeError(f"cancel must be threading.Event or None, not {type(cancel).__name__}")
        with process().call_under_way():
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
            # Only the caller's own `cancel` cancels the run. A close sets the turn's event to end
            # a wait in Python on a gate or a tool, and stops the program itself, as a close.
            return self._door_finish(
                turn, lambda: _drive.drive_sync(*turn[:2], cancel=cancel, leaves=True)
            )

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
        with process().async_call_under_way():
            if executor is not None:
                await loop.run_in_executor(executor, _noop)
            turn = self._door_turn(
                code,
                max_fuel,
                timeout_s,
                max_output_bytes,
                stdin,
                on_output,
                output_keep,
                None,
                True,
            )
            try:
                pool = executor if executor is not None else process().get_executor()
                hurry_step = functools.partial(hurry, pool, turn[0].step)
                turn[2].tell_loop = functools.partial(loop.call_soon_threadsafe, hurry_step)
                if turn[0].ended() is not None:
                    # A close that came before this line told no loop. The step is submitted
                    # before the loop runs this.
                    loop.call_soon(hurry_step)
                out = await _drive.drive_async(*turn[:2], executor=executor, abandons=True)
            except BaseException as exc:
                try:
                    await self._leave_async(turn[0], executor)
                    self._door_abort(turn, exc)
                finally:
                    try:
                        turn[0].leave()
                    except Exception:
                        pass
                raise
            return self._door_finish(turn, lambda: out)

    def close(self) -> None:
        """Close the session, running the program's own shutdown. A turn under way is cancelled
        and the session ends `closed`: wasiverse waits for a step in flight, and a turn that
        waits on the caller's gate or tool ends at once, its wait in Python with it. The
        shutdown calls no tool, gate, or host function of the caller's. A `RuntimeWarning` names
        each write of the shutdown's that a mount failed to take, since a close returns nothing."""
        self._close()

    def _close(self, within_s: float | None = None) -> None:
        """Close the session. Another thread's step or shutdown is waited for, no longer than
        `within_s` when that is given."""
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
        with process().call_under_way(closes=True):
            active = self._active_turn_cancel
            if active is not None:
                active.set()
            try:
                record = native.close(within_s)
            finally:
                active = self._active_turn_cancel
                if active is not None:
                    active.set()
                    # A turn whose step still waits for a place has ended, and its caller hears
                    # so now.
                    active.hurry()
                # A wait that was cut short leaves the session to the thread still in it, whose
                # shutdown may yet ask for the files the mounts' adapters hold.
                if within_s is None or native.wait_ended(0.0) is not None:
                    self._let_go_of(native)
        lost = [] if record is None else _failures(_run.file_record(record))
        if lost:
            more = f", and {len(lost) - 5} more" if len(lost) > 5 else ""
            warnings.warn(
                f"a mount failed as the session closed: {'; '.join(lost[:5])}{more}",
                RuntimeWarning,
                stacklevel=3,
            )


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
    params = dict(locals())
    return Session._open(_run.call_params(params))
