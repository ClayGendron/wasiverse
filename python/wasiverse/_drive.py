"""The loop that steps a run of wasiverse, synchronously or on an event loop.

Wasiverse runs the program with Python's lock released and answers what it can alone. It
hands this loop only what needs the caller's code: a host call for the `on_host_call=`
callback, a file operation under a mount the caller serves, a tool call for the caller's gate and
tool, and output as it is written for `on_output`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import signal
import socket
import threading
import warnings
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from wasiverse import _mounts
from wasiverse._process import _ShuttingDown, process, translate_native_error
from wasiverse._types import Errno, OutputChunk

if TYPE_CHECKING:
    from wasiverse._door_tools import DoorTools

_CANCEL_POLL_S = 0.01


def _cancel_run(run: Any) -> None:
    try:
        with process().native_call():
            run.cancel()
    except _ShuttingDown:
        pass


def _cancel_leaving(run: Any) -> None:
    try:
        with process().native_call():
            run.cancel_leaving()
    except _ShuttingDown:
        pass


def _step_run(run: Any) -> dict[str, Any]:
    with process().native_call(target=run):
        event: dict[str, Any] = run.step()
        return event


def _step_on_drain(run: Any) -> dict[str, Any]:
    with process().native_call(allow_on_drain=True, target=run):
        run.cancel()
        event: dict[str, Any] = run.step()
        return event


class Answers:
    """The caller's code a run's events are answered with."""

    def __init__(
        self,
        *,
        dispatcher: _mounts._MountDispatcher,
        host: Callable[[bytes], bytes | bytearray | memoryview] | None,
        on_output: Callable[[OutputChunk], object] | None,
        tools: DoorTools | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        self._host = host
        self._on_output = on_output
        self.tools = tools

    def close(self) -> None:
        """Stop the call's tools waiting. Never raises."""
        if self.tools is not None:
            self.tools.close()

    def cancel_tools(self) -> None:
        """Tell the call's tools the call is cancelled. Never raises."""
        if self.tools is not None:
            self.tools.cancel()

    def raw(self, request: bytes) -> bytes | None:
        """The bytes the program reads back, or `None` when the callback fails or gives none."""
        if self._host is None:
            return None
        try:
            ans = self._host(request)
        except Exception:
            return None
        return bytes(ans) if isinstance(ans, (bytes, bytearray, memoryview)) else None

    def output(self, event: dict[str, Any]) -> None:
        """Deliver one piece of output; a callback that raises gets no more of it."""
        cb = self._on_output
        if cb is None:
            return
        chunk = OutputChunk(
            str(event["stream"]), bytes(event["data"]), truncated=bool(event["truncated"])
        )
        try:
            cb(chunk)
        except Exception as e:
            self._on_output = None
            warnings.warn(
                f"on_output raised {type(e).__name__}: {e}; remaining output will not be delivered",
                RuntimeWarning,
                stacklevel=2,
            )


def _start_cancel_bridge(
    cancel: threading.Event | None, run: Any
) -> tuple[threading.Event, threading.Thread | None]:
    """Cancel the run when the caller's event is set, from a watcher thread."""
    done = threading.Event()
    if cancel is None:
        return done, None
    if cancel.is_set():
        _cancel_run(run)
        return done, None

    def _watch() -> None:
        while not done.is_set():
            if cancel.wait(_CANCEL_POLL_S):
                _cancel_run(run)
                return

    t = threading.Thread(target=_watch, name="wasiverse-cancel-bridge", daemon=True)
    t.start()
    return done, t


class _Interrupt:
    """Ctrl-C during a synchronous run on the main thread. Python runs its signal handler only
    between bytecodes, and a step holds the thread in the engine, so the signal's byte, written
    to a wakeup socket by the C handler at once, is what stops the program and its tools; the
    handler then marks the call, and the loop raises `KeyboardInterrupt` once it has ended."""

    def __init__(self, run: Any, answers: Answers, *, leaves: bool) -> None:
        self.raised = False
        self._run, self._answers = run, answers
        # A session's caller leaves its turn at Ctrl-C, and the session ends as a leave ends it.
        self._cancel: Callable[[], None] = (
            (lambda: _cancel_leaving(run)) if leaves else (lambda: _cancel_run(run))
        )
        self._prev: Any = signal.getsignal(signal.SIGINT)
        self._reader, writer = socket.socketpair()
        writer.setblocking(False)
        self._writer = writer
        self._prev_fd = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
        signal.signal(signal.SIGINT, self._on_sigint)
        self._watcher = threading.Thread(
            target=self._watch, name="wasiverse-interrupt", daemon=True
        )
        self._watcher.start()

    def _stop(self) -> None:
        self._cancel()
        self._answers.cancel_tools()

    def _on_sigint(self, _signum: int, _frame: Any) -> None:
        self.raised = True
        self._stop()

    def _watch(self) -> None:
        while True:
            try:
                got = self._reader.recv(64)
            except OSError:
                return
            if not got:
                return
            if signal.SIGINT in got:
                self._stop()

    def close(self) -> None:
        signal.set_wakeup_fd(self._prev_fd)
        signal.signal(signal.SIGINT, self._prev)
        self._writer.close()
        self._reader.close()
        self._watcher.join(timeout=1.0)


def drive_sync(
    run: Any,
    answers: Answers,
    *,
    cancel: threading.Event | None,
    leaves: bool = False,
    on_cancel: tuple[Callable[[], None], ...] = (),
) -> dict[str, Any]:
    """Step `run` to its end on this thread. Ctrl-C and the caller's `cancel` stop the program,
    and Ctrl-C is raised again once it has stopped. With `leaves`, a session's turn, Ctrl-C is
    the caller leaving the turn, and its owner ends the session as a leave ends it."""
    state = process()
    with state.active_call(run, answers.cancel_tools, *on_cancel):
        done_ev, watcher = _start_cancel_bridge(cancel, run)
        interrupt = (
            _Interrupt(run, answers, leaves=leaves)
            if threading.current_thread() is threading.main_thread()
            else None
        )
        try:
            while True:
                # The caller's code that answered the last event may have set `cancel`. The watcher
                # thread would tell the run only once it is scheduled, while the run goes on and
                # asks the caller more, so the run is told here before it takes another step.
                if cancel is not None and cancel.is_set():
                    with state.native_call():
                        run.cancel()
                try:
                    event = _step_run(run)
                except BaseException as exc:
                    raise translate_native_error(exc) from None
                kind = event["kind"]
                if kind == "done":
                    if interrupt is not None and interrupt.raised:
                        raise KeyboardInterrupt
                    output: dict[str, Any] = event["output"]
                    return output
                if kind == "output":
                    answers.output(event)
                elif kind == "raw":
                    reply = answers.raw(bytes(event["request"]))
                    with state.native_call(target=run):
                        run.answer_raw(reply)
                elif kind == "fs":
                    fs_reply = answers.dispatcher.handle_sync(0, event["request"])
                    with state.native_call(target=run):
                        run.answer_file(fs_reply)
                elif kind in ("gate", "tool") and answers.tools is not None:
                    answers.tools.answer_sync(run, event)
        finally:
            done_ev.set()
            if watcher is not None:
                watcher.join(timeout=1.0)
            if interrupt is not None:
                interrupt.close()


async def drain(in_flight: asyncio.Future[Any], cancel: Callable[[], None] | None) -> None:
    """Wait until the work in flight on the executor ends, resisting repeated cancellation.

    With `cancel`, the program is asked to stop first; without it (a compile, which cannot be
    stopped) the wait alone keeps the work from outliving the cancelled call. An error the work
    raises meanwhile is dropped, since the caller raises the cancellation again.
    """
    if cancel is not None:
        cancel()
    while not in_flight.done():
        try:
            await asyncio.shield(in_flight)
        except asyncio.CancelledError:
            if cancel is not None:
                cancel()
        except BaseException:
            break


def _given_up(run: Any, answers: Answers | None, request: dict[str, Any]) -> None:
    """Answer a file call of a run its caller has left: the call is cancelled. With `answers`, a
    one-shot run's, a close is still made, with no commit, so the mount lets the file go and
    keeps none of what it was not answered for: the caller never takes the run's result, and
    nothing is written or committed after it left."""
    if answers is not None and request.get("op") == "close":
        answers.dispatcher.handle_sync(0, {**request, "commit": False})
    with process().native_call():
        run.answer_file(_mounts._err_reply(0, Errno.ECANCELED))


async def _stop_cancelled(
    loop: asyncio.AbstractEventLoop,
    pool: concurrent.futures.Executor,
    run: Any,
    held: dict[str, Any] | None,
    answers: Answers | None,
) -> None:
    """A task cancelled while its call waited on the caller's code or on a step. The program is
    told to stop and stepped until it has, so the call ends `cancelled` here as it does when the
    cancel lands during a step, whichever moment the cancel found. `held` is the event the call
    still holds, answered first. A file call goes by `_given_up`, its `answers` a one-shot run's;
    without them, a session's, the first file call is left for the call's owner to end."""
    state = process()
    if state.exiting():
        return
    try:
        with state.native_call():
            run.cancel()
        event = held
        while True:
            if event is not None:
                kind = event["kind"]
                if kind == "done":
                    return
                if kind in ("gate", "tool"):
                    with state.native_call():
                        run.answer_cancelled()
                elif kind == "raw":
                    with state.native_call():
                        run.answer_raw(None)
                elif kind == "fs":
                    if answers is None:
                        return
                    _given_up(run, answers, event["request"])
            if state.exiting():
                return
            in_flight: asyncio.Future[dict[str, Any]] = loop.run_in_executor(pool, _step_run, run)
            await drain(in_flight, lambda: _cancel_run(run))
            event = in_flight.result()
    except BaseException:
        return


async def drive_async(
    run: Any,
    answers: Answers,
    *,
    executor: concurrent.futures.Executor | None,
    abandons: bool = False,
    on_cancel: tuple[Callable[[], None], ...] = (),
) -> dict[str, Any]:
    """Step `run` to its end, each step on the executor and each answer on the loop. A cancelled
    task stops the program and waits for the step in flight before it raises. With `abandons`,
    a session's turn, a task cancelled while it holds a file call raises at once and leaves the
    call held, for its owner to abandon."""
    state = process()
    with state.active_call(run, answers.cancel_tools, *on_cancel, allow_on_drain=True):
        return await _drive_async(run, answers, executor=executor, abandons=abandons)


def _drain_cancelled_on_thread(
    run: Any,
    held: dict[str, Any] | None,
    answers: Answers,
    *,
    abandons: bool,
) -> dict[str, Any]:
    """Finish an already-cancelled async run on its non-daemon thread during shutdown."""
    state = process()
    event = held
    try:
        while True:
            if event is not None:
                kind = event["kind"]
                if kind == "done":
                    output: dict[str, Any] = event["output"]
                    return output
                if kind == "output":
                    answers.output(event)
                elif kind in ("gate", "tool"):
                    with state.native_call(allow_on_drain=True, target=run):
                        run.answer_cancelled()
                elif kind == "raw":
                    with state.native_call(allow_on_drain=True, target=run):
                        run.answer_raw(None)
                elif kind == "fs":
                    if not abandons and event["request"].get("op") == "close":
                        answers.dispatcher.handle_sync(0, {**event["request"], "commit": False})
                    with state.native_call(allow_on_drain=True, target=run):
                        run.answer_file(_mounts._err_reply(0, Errno.ECANCELED))
            event = _step_on_drain(run)
    except BaseException as exc:
        raise translate_native_error(exc) from None


def _next_step(
    loop: asyncio.AbstractEventLoop, pool: concurrent.futures.Executor, run: Any
) -> asyncio.Future[dict[str, Any]]:
    """The run's next step, on the executor."""
    if not process().exiting():
        try:
            return loop.run_in_executor(pool, _step_run, run)
        except RuntimeError:
            if not process().exiting():
                raise
    # Shutdown has started, so no daemon worker may enter native code. A non-daemon thread drains
    # its already-cancelled run directly. A daemon thread raises `_ShuttingDown` before calling in.
    stepped: asyncio.Future[dict[str, Any]] = loop.create_future()
    try:
        stepped.set_result(_step_on_drain(run))
    except Exception as exc:
        stepped.set_exception(exc)
    return stepped


async def _drive_async(
    run: Any,
    answers: Answers,
    *,
    executor: concurrent.futures.Executor | None,
    abandons: bool,
) -> dict[str, Any]:
    state = process()
    loop = asyncio.get_running_loop()
    pool = executor if executor is not None else state.get_executor()
    cancel_fn = (lambda: _cancel_leaving(run)) if abandons else (lambda: _cancel_run(run))
    while True:
        in_flight = _next_step(loop, pool, run)
        try:
            event = await asyncio.shield(in_flight)
        except _ShuttingDown:
            if threading.current_thread().daemon or state.final_closing():
                raise
            return _drain_cancelled_on_thread(run, None, answers, abandons=abandons)
        except asyncio.CancelledError:
            # A session's caller leaves its turn, and its owner ends the session as a leave
            # ends it, even when the step it waited for ends the turn.
            await drain(in_flight, cancel_fn)
            # A one-shot run's step may have handed back a file call, such as a close of its
            # exit, that the leave must still end; a session's owner ends its turn itself.
            if not abandons and not in_flight.cancelled() and in_flight.exception() is None:
                await _stop_cancelled(loop, pool, run, in_flight.result(), answers)
            raise
        except BaseException as exc:
            raise translate_native_error(exc) from None
        kind = event["kind"]
        if kind == "done":
            output: dict[str, Any] = event["output"]
            return output
        if state.exiting() and not threading.current_thread().daemon and not state.final_closing():
            return _drain_cancelled_on_thread(run, event, answers, abandons=abandons)
        if kind == "output":
            answers.output(event)
        elif kind == "raw":
            raw_reply = answers.raw(bytes(event["request"]))
            try:
                with state.native_call(target=run):
                    run.answer_raw(raw_reply)
            except _ShuttingDown:
                if threading.current_thread().daemon or state.final_closing():
                    raise
                with state.native_call(allow_on_drain=True, target=run):
                    run.answer_raw(raw_reply)
                return _drain_cancelled_on_thread(run, None, answers, abandons=abandons)
        elif kind == "fs":
            try:
                reply = await answers.dispatcher.handle_async(0, event["request"])
            except asyncio.CancelledError:
                # A session's turn is given up as it stands. Answering the call and stepping on
                # could let the turn end by its own ending, which hands its files over and runs
                # the shutdown after the caller has left.
                if not abandons:
                    await _stop_cancelled(loop, pool, run, event, answers)
                raise
            try:
                with state.native_call(target=run):
                    run.answer_file(reply)
            except _ShuttingDown:
                if threading.current_thread().daemon or state.final_closing():
                    raise
                with state.native_call(allow_on_drain=True, target=run):
                    run.answer_file(reply)
                return _drain_cancelled_on_thread(run, None, answers, abandons=abandons)
        elif kind in ("gate", "tool") and answers.tools is not None:
            try:
                await answers.tools.answer_async(run, event)
            except _ShuttingDown:
                if threading.current_thread().daemon or state.final_closing():
                    raise
                with state.native_call(allow_on_drain=True, target=run):
                    run.answer_cancelled()
                return _drain_cancelled_on_thread(run, None, answers, abandons=abandons)
            except asyncio.CancelledError:
                # No file call is held, so stopping the program here ends the turn by the stop's
                # row, which hands nothing over and runs no shutdown, and the turn ends
                # `cancelled`. The wait has answered the call itself.
                await _stop_cancelled(loop, pool, run, None, None if abandons else answers)
                raise
