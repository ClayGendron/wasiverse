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
from wasiverse._mounts import drain
from wasiverse._process import process, python_waits_for_this_thread, translate_native_error
from wasiverse._types import Errno, OutputChunk

if TYPE_CHECKING:
    from wasiverse._door_tools import DoorTools

_CANCEL_POLL_S = 0.01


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


def _start_cancel_bridge(cancel: threading.Event | None, run: Any) -> Callable[[], None]:
    """Cancel the run when the caller's event is set, from a watcher thread. What is returned ends
    the watch: once it returns, the watcher cancels nothing, so a session's next turn is safe
    from it, and no one waits for the thread to wake and end."""
    done = threading.Event()
    lock = threading.Lock()

    def end() -> None:
        with lock:
            done.set()

    if cancel is None:
        return end
    if cancel.is_set():
        run.cancel()
        return end

    def _watch() -> None:
        while not done.is_set():
            if cancel.wait(_CANCEL_POLL_S):
                with lock:
                    if not done.is_set():
                        run.cancel()
                return

    threading.Thread(target=_watch, name="wasiverse-cancel-bridge", daemon=True).start()
    return end


class _Interrupt:
    """Ctrl-C during a synchronous run on the main thread. Python runs its signal handler only
    between bytecodes, and a step holds the thread in the engine, so the signal's byte, written
    to a wakeup socket by the C handler at once, is what stops the program and its tools; the
    handler then marks the call, and the loop raises `KeyboardInterrupt` once it has ended."""

    def __init__(self, run: Any, answers: Answers, *, leaves: bool) -> None:
        self.raised = False
        self._run, self._answers = run, answers
        # A session's caller leaves its turn at Ctrl-C, and the session ends as a leave ends it.
        self._cancel = run.cancel_leaving if leaves else run.cancel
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


class _Stop:
    """How Python's exit stops a blocking run: the program, and the wait for a tool of its."""

    def __init__(self, run: Any, answers: Answers) -> None:
        self._run, self._answers = run, answers

    def cancel(self) -> None:
        self._run.cancel()
        self._answers.cancel_tools()


def drive_sync(
    run: Any, answers: Answers, *, cancel: threading.Event | None, leaves: bool = False
) -> dict[str, Any]:
    """Step `run` to its end on this thread. Ctrl-C and the caller's `cancel` stop the program,
    and Ctrl-C is raised again once it has stopped. With `leaves`, a session's turn, Ctrl-C is
    the caller leaving the turn, and its owner ends the session as a leave ends it. On a thread
    Python does not wait for, the run is stopped as Python exits."""
    if python_waits_for_this_thread():
        return _drive_sync(run, answers, cancel=cancel, leaves=leaves)
    with process().stepping(_Stop(run, answers), asynchronous=False):
        return _drive_sync(run, answers, cancel=cancel, leaves=leaves)


def _drive_sync(
    run: Any, answers: Answers, *, cancel: threading.Event | None, leaves: bool
) -> dict[str, Any]:
    end_watch = _start_cancel_bridge(cancel, run)
    interrupt = (
        _Interrupt(run, answers, leaves=leaves)
        if threading.current_thread() is threading.main_thread()
        else None
    )
    try:
        while True:
            # The caller's code that answered the last event may have set `cancel`. The watcher
            # thread would tell the run only once it is scheduled, while the run goes on and asks
            # the caller more, so the run is told here before it takes another step.
            if cancel is not None and cancel.is_set():
                run.cancel()
            try:
                event: dict[str, Any] = run.step()
            except BaseException as exc:
                raise translate_native_error(exc) from None
            kind = event["kind"]
            if kind == "done":
                if interrupt is not None and interrupt.raised:
                    raise KeyboardInterrupt
                output: dict[str, Any] = event["output"]
                return output
            try:
                if kind == "output":
                    answers.output(event)
                elif kind == "raw":
                    run.answer_raw(answers.raw(bytes(event["request"])))
                elif kind == "fs":
                    run.answer_file(answers.dispatcher.handle_sync(0, event["request"]))
                elif kind in ("gate", "tool") and answers.tools is not None:
                    answers.tools.answer_sync(run, event)
            except BaseException:
                # The caller leaves the run by an exception of its own code's. A session's owner
                # ends its turn itself.
                if not leaves:
                    _stop_left(run, None if kind == "output" else event, answers)
                raise
    finally:
        end_watch()
        if interrupt is not None:
            interrupt.close()


def _stop_left(run: Any, held: dict[str, Any] | None, answers: Answers) -> None:
    """Stop a one-shot run whose caller left it by an exception, as `_stop_cancelled` does for a
    cancelled task: the program is stepped until it has stopped, and each file still open is
    closed with no commit. `held` is the event the caller left unanswered."""
    run.cancel()
    try:
        event = held
        while event is None or event["kind"] != "done":
            if event is not None and event["kind"] == "fs":
                request = event["request"]
                if request["op"] == "close":
                    answers.dispatcher.handle_sync(0, {**request, "commit": False})
                run.answer_file(_mounts._err_reply(0, Errno.ECANCELED))
            elif event is not None:
                _cancelled(run, event)
            event = run.step()
    except BaseException:
        return


def _cancelled(run: Any, event: dict[str, Any]) -> None:
    """Answer an event that is not a file call, of a run its caller has left."""
    if event["kind"] in ("gate", "tool"):
        run.answer_cancelled()
    elif event["kind"] == "raw":
        run.answer_raw(None)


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
    still holds, answered first. With `answers`, a one-shot run's, a file call is cancelled, and
    a close is still made, with no commit, so the mount lets the file go and keeps none of what
    it was not answered for: the caller never takes the run's result, and nothing is written or
    committed after it left. Without them, a session's, the first file call is left for the
    call's owner to end."""
    run.cancel()
    try:
        event = held
        while True:
            if event is not None:
                if event["kind"] == "done":
                    return
                if event["kind"] == "fs":
                    if answers is None:
                        return
                    if event["request"]["op"] == "close":
                        await answers.dispatcher.discard_async(event["request"])
                    run.answer_file(_mounts._err_reply(0, Errno.ECANCELED))
                else:
                    _cancelled(run, event)
            in_flight: asyncio.Future[dict[str, Any]] = loop.run_in_executor(pool, run.step)
            await drain(in_flight, run.cancel)
            event = in_flight.result()
    except BaseException:
        return


async def _answer_file(run: Any, answers: Answers, request: dict[str, Any]) -> None:
    """Answer a file call with its mount's answer, awaited for the time the run has left. Past
    it the provider's method is cancelled where it waits, and the run is stopped `timeout`."""
    if request["op"] == "close" and not request["commit"]:
        run.answer_file(await answers.dispatcher.discard_async(request))
        return
    try:
        async with asyncio.timeout(run.wait_limit()):
            reply = await answers.dispatcher.handle_async(0, request)
    except TimeoutError:
        run.answer_timeout()
    else:
        run.answer_file(reply)


async def drive_async(
    run: Any,
    answers: Answers,
    *,
    executor: concurrent.futures.Executor | None,
    abandons: bool = False,
) -> dict[str, Any]:
    """Step `run` to its end, each step on the executor and each answer on the loop. A cancelled
    task stops the program and waits for the step in flight before it raises. With `abandons`,
    a session's turn, a task cancelled while it holds a file call raises at once and leaves the
    call held, for its owner to abandon."""
    with process().stepping(run, asynchronous=True):
        return await _drive_async(run, answers, executor=executor, abandons=abandons)


def _next_step(
    loop: asyncio.AbstractEventLoop, pool: concurrent.futures.Executor, run: Any
) -> asyncio.Future[dict[str, Any]]:
    """The run's next step, on the executor."""
    try:
        return loop.run_in_executor(pool, run.step)
    except RuntimeError:
        # A step releases Python's lock. Python waits for no daemon thread, so it could shut
        # down during a step on one and end the thread inside wasiverse. The call ends with
        # Python's own error there.
        if not process().main_thread_ended() or not python_waits_for_this_thread():
            raise
    # The main thread has ended: Python's executors take no more work, and the run is stopped.
    # A step may still have handed back output it had queued before it saw the stop. What is
    # left of a stopped run returns at once, so it is taken here, on the loop's own thread.
    run.cancel()
    stepped: asyncio.Future[dict[str, Any]] = loop.create_future()
    try:
        stepped.set_result(run.step())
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
    loop = asyncio.get_running_loop()
    pool = executor if executor is not None else process().get_executor()
    while True:
        in_flight = _next_step(loop, pool, run)
        try:
            event = await asyncio.shield(in_flight)
        except asyncio.CancelledError:
            # A session's caller leaves its turn, and its owner ends the session as a leave
            # ends it, even when the step it waited for ends the turn.
            await drain(in_flight, run.cancel_leaving if abandons else run.cancel)
            # A one-shot run's step may have handed back a file call, such as a close of its
            # exit, that the leave must still end; a session's owner ends its turn itself.
            if not abandons and not in_flight.cancelled() and in_flight.exception() is None:
                left = _stop_cancelled(loop, pool, run, in_flight.result(), answers)
                await drain(loop.create_task(left), None)
            raise
        except BaseException as exc:
            raise translate_native_error(exc) from None
        kind = event["kind"]
        if kind == "done":
            output: dict[str, Any] = event["output"]
            return output
        # What the caller leaves unanswered if it leaves here.
        held: dict[str, Any] | None = event
        try:
            if kind == "output":
                held = None
                answers.output(event)
            elif kind == "raw":
                run.answer_raw(answers.raw(bytes(event["request"])))
            elif kind == "fs":
                await _answer_file(run, answers, event["request"])
            elif kind in ("gate", "tool") and answers.tools is not None:
                try:
                    await answers.tools.answer_async(run, event)
                except asyncio.CancelledError:
                    # The wait has answered the call itself.
                    held = None
                    if abandons:
                        # No file call is held, so stopping the program here ends the turn by the
                        # stop's row, which hands nothing over and runs no shutdown, and the turn
                        # ends `cancelled`.
                        left = _stop_cancelled(loop, pool, run, None, None)
                        await drain(loop.create_task(left), None)
                    raise
        except BaseException:
            # A session's turn is given up as it stands. Answering the call and stepping on could
            # let the turn end by its own ending, which hands its files over and runs the shutdown
            # after the caller has left.
            if not abandons:
                left = _stop_cancelled(loop, pool, run, held, answers)
                await drain(loop.create_task(left), None)
            raise
