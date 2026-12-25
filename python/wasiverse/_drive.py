"""The loop that steps a run of wasiverse, synchronously or on an event loop.

Wasiverse runs the program with Python's lock released and answers what it can alone. It
hands this loop only what needs the caller's code: a host call for the `on_host_call=`
callback, a file operation under a mount the caller serves, a tool call for the caller's gate and
tool, and output as it is written for `on_output`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import signal
import socket
import threading
import warnings
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from wasiverse import _mounts
from wasiverse._mounts import drain
from wasiverse._process import (
    Stage,
    hurry,
    process,
    python_waits_for_this_thread,
    run_at,
    translate_native_error,
)
from wasiverse._types import OutputChunk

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


class Watcher:
    """A thread that waits for the byte Python's C handler writes for each signal, and stops the
    call it serves at Ctrl-C's. To make one takes longer than a short run, so the process keeps
    one between calls."""

    def __init__(self) -> None:
        self.stop: Callable[[], None] | None = None  # the call it serves
        self._reader, self._writer = socket.socketpair()
        self._writer.setblocking(False)
        self.fd = self._writer.fileno()
        self._thread = threading.Thread(target=self._watch, name="wasiverse-interrupt", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _watch(self) -> None:
        while True:
            try:
                got = self._reader.recv(64)
            except OSError:
                return
            if not got:
                return
            stop = self.stop
            if signal.SIGINT in got and stop is not None:
                stop()

    def listens(self) -> bool:
        """Whether its thread runs. The system may have refused it one."""
        return self._thread.is_alive()

    def close(self, *, forked: bool = False) -> None:
        """End the thread. In a forked child there is none, and the sockets are the parent's too."""
        self._writer.close()
        self._reader.close()
        if not forked and self._thread.ident is not None:
            self._thread.join(timeout=1.0)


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
        self._prev_fd: int | None = None
        self._watcher: Watcher | None = None
        self._watches = False

    def watch(self) -> None:
        """Take the process's Ctrl-C, which `close` gives back. The handler is set first, so each
        Ctrl-C the watcher hears of is one that this call has marked."""
        self._watches = True
        signal.signal(signal.SIGINT, self._on_sigint)
        self._watcher = watcher = process().kept_watcher()
        if watcher is None:
            self._watcher = watcher = Watcher()
            watcher.start()
        else:
            process().take_watcher(watcher)
        watcher.stop = self._stop
        self._prev_fd = signal.set_wakeup_fd(watcher.fd, warn_on_full_buffer=False)

    def _stop(self) -> None:
        self._cancel()
        self._answers.cancel_tools()

    def _on_sigint(self, _signum: int, _frame: Any) -> None:
        self.raised = True
        self._stop()

    def close(self) -> None:
        """Give the process's Ctrl-C back. Called again, it does what is left of that."""
        watcher = self._watcher
        if self._prev_fd is not None:
            signal.set_wakeup_fd(self._prev_fd)
        elif watcher is not None and (fd := signal.set_wakeup_fd(-1)) != watcher.fd:
            # Not taken yet. Were it the watcher's, a handler had raised just as it was taken.
            signal.set_wakeup_fd(fd)
        if self._watches:
            signal.signal(signal.SIGINT, self._prev)
        if watcher is None:
            return
        watcher.stop = None
        # Python has run the handler of every Ctrl-C by now. The watcher may still be about to
        # tell of one, and would then stop the next call it served.
        if self.raised or not watcher.listens() or not process().keep_watcher(watcher):
            watcher.close()
        self._watcher = None


class _Stop:
    """How Python's exit stops a run, from the thread the exit is on: the program, and the wait
    for a gate or a tool of its. That wait looks at the tools' event by itself, a blocking one and
    one on a loop alike, so nothing is asked of the thread the run is on."""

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
        if interrupt is not None:
            interrupt.watch()
        while True:
            # The caller's code that answered the last event may have set `cancel`. The watcher
            # thread would tell the run only once it is scheduled, while the run goes on and asks
            # the caller more, so the run is told here before it takes another step.
            if cancel is not None and cancel.is_set():
                run.cancel()
            try:
                event: dict[str, Any] = run.step()
            except Exception as exc:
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
                run.answer_raw(answers.raw(bytes(event["request"])))
            elif kind == "fs":
                _answer_file(run, answers, event["request"])
            elif kind in ("gate", "tool") and answers.tools is not None:
                answers.tools.answer_sync(run, event)
    except BaseException:
        # The caller leaves the run by an exception of its own code's, a signal's handler among
        # it. A session's owner ends its turn itself.
        gives_up = not leaves
        while gives_up:
            try:
                _give_up(run, answers)
                gives_up = False
            except BaseException:
                # Another signal came just as the call began, before it could catch anything.
                continue
        raise
    finally:
        # A signal's handler may raise here too, and Ctrl-C is the caller's again all the same.
        # The tries are bounded, for a handler that raises each time.
        raised: BaseException | None = None
        tries = 8
        while tries:
            tries -= 1
            try:
                end_watch()
                if interrupt is not None:
                    interrupt.close()
                tries = 0
            except BaseException as exc:
                raised = exc if raised is None else raised
        try:
            if raised is not None:
                raise raised
        finally:
            raised = None  # its traceback holds this frame


def _keeps_nothing(request: dict[str, Any]) -> bool:
    """Whether a file call is the close of a run that was stopped or left. It is made once for
    each file, so once the mount was `asked`, it is answered, whatever the mount raised. One cut
    short before that is left to be asked for again."""
    return bool(request["op"] == "close" and not request["commit"])


def _answer_file(run: Any, answers: Answers, request: dict[str, Any]) -> None:
    """Answer a file call with its mount's answer. No call stands between the two, so a signal's
    handler cannot raise there and lose a file the mount has opened."""
    try:
        run.answer_file(answers.dispatcher.handle_sync(0, request))
    except BaseException:
        # No call stands before the answer, where another signal's handler could raise.
        if "asked" in request and request["op"] == "close" and not request["commit"]:
            try:
                run.answer_file(_mounts.DISCARDED)
            except Exception:
                pass  # the run had its answer just before the exception came
        raise


def _give_up(run: Any, answers: Answers) -> None:
    """Stop a one-shot run whose caller left it by an exception, and step it until it has. Each
    file still open is closed with no commit. The run says what the caller held and never
    answered, since the exception of a signal's handler can take the place of the event a step
    gave. Another exception ends none of this."""
    refused = unasked = 0
    while refused < 3:
        try:
            try:
                run.give_up()
                event = run.step()
            except Exception:
                # A run that has ended refuses each time, and a signal's handler raised once.
                refused += 1
                continue
            refused = 0
            if event["kind"] == "done":
                return
            if event["kind"] == "fs" and _keeps_nothing(event["request"]):
                # A close whose mount was never asked is given again by the next step, unless
                # each try fails so.
                request = event["request"]
                if unasked == 8:
                    unasked = 0
                    run.answer_file(_mounts.DISCARDED)
                    continue
                unasked += 1
                try:
                    _answer_file(run, answers, request)
                    unasked = 0
                finally:
                    if "asked" in request:
                        unasked = 0
        except BaseException:
            continue


async def _give_up_async(
    loop: asyncio.AbstractEventLoop,
    pool: concurrent.futures.Executor,
    run: Any,
    answers: Answers,
) -> None:
    """As `_give_up`, with each step on the executor and each close on the loop. The caller never
    takes the run's result, and nothing is written or committed after it left. An executor that
    takes no more work, one the caller shut down or any as Python exits, may be why the run is
    given up, so the steps are then taken on the loop's own thread."""
    try:
        while True:
            run.give_up()
            try:
                in_flight: asyncio.Future[dict[str, Any]] = run_at(loop, pool, Stage.ENDS, run.step)
            except RuntimeError:
                in_flight = _step_here(loop, run)
            await drain(in_flight, None)
            event = in_flight.result()
            if event["kind"] == "done":
                return
            if event["kind"] == "fs" and _keeps_nothing(event["request"]):
                reply, _ = await answers.dispatcher.discard_async(event["request"])
                run.answer_file(reply)
    except BaseException:
        return


async def _stop_a_turn(
    loop: asyncio.AbstractEventLoop, pool: concurrent.futures.Executor, run: Any
) -> None:
    """A task cancelled while its turn waited on the caller's gate or tool, which has its answer.
    The program is stopped and stepped until it has ended, so the turn ends `cancelled` here as
    it does when the cancel lands during a step. The first file call is left for the turn's
    owner to end."""
    run.cancel()
    try:
        while True:
            in_flight: asyncio.Future[dict[str, Any]] = run_at(loop, pool, Stage.ENDS, run.step)
            await drain(in_flight, run.cancel)
            kind = in_flight.result()["kind"]
            if kind in ("done", "fs"):
                return
            if kind in ("gate", "tool"):
                run.answer_cancelled()
            elif kind == "raw":
                run.answer_raw(None)
    except BaseException:
        return


async def _discard(
    answers: Answers, request: dict[str, Any]
) -> tuple[dict[str, Any], BaseException | None]:
    """Close a file with no commit, to the end of that close. A cancel of the caller's task that
    comes meanwhile cuts nothing short, or the close would run on beside a second one. Beside the
    answer comes what the call is to raise once the run has it."""
    closing = asyncio.ensure_future(answers.dispatcher.discard_async(request))
    cancelled: asyncio.CancelledError | None = None
    while not closing.done():
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError as exc:
            cancelled = exc
    reply, raised = closing.result() if not closing.cancelled() else (_mounts.DISCARDED, None)
    return reply, raised if raised is not None else cancelled


async def _answer_file_async(run: Any, answers: Answers, request: dict[str, Any]) -> None:
    """Answer a file call with its mount's answer, awaited for the time the run has left. Past
    it the provider's method is cancelled where it waits, and the run is stopped `timeout`. A
    commit cut short so is half done, and the mount is told to let the file go."""
    raises: BaseException | None = None
    if _keeps_nothing(request):
        reply, raises = await _discard(answers, request)
        run.answer_file(reply)
    else:
        limit = asyncio.timeout(run.wait_limit())
        try:
            async with limit:
                reply = await answers.dispatcher.handle_async(0, request)
        except TimeoutError:
            if not limit.expired():
                raise  # a signal's handler raised it, and no limit of the run's
            if request["op"] == "close":
                _, raises = await _discard(answers, request)
            run.answer_timeout()
        else:
            run.answer_file(reply)
    if raises is not None:
        raise raises


class StartsInFirstStep:
    """A run that starts in its first step, on the thread that takes it. A cancel may come before
    then, and stops the run as it starts, before any of its program runs. A run whose caller left
    before then never starts, so nothing is compiled for it."""

    def __init__(self, start: Callable[[], Any]) -> None:
        self._start = start
        self._run: Any = None
        self._cancelled = False
        self._left = False

    def has_started(self) -> bool:
        return self._run is not None

    def step(self, sleeps: bool = False) -> dict[str, Any]:
        if self._run is None:
            if self._left:
                raise RuntimeError("the caller left before the run started")
            self._run = self._start()
            # A cancel sets the mark before it looks for the run, so one of the two sees the other.
            if self._cancelled:
                self._run.cancel()
        event: dict[str, Any] = self._run.step(sleeps)
        return event

    def cancel(self) -> None:
        self._cancelled = True
        if self._run is not None:
            self._run.cancel()

    def leave(self) -> None:
        """The caller takes no result of the run any more."""
        self._left = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._run, name)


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
    with process().stepping(_Stop(run, answers), asynchronous=True):
        return await _drive_async(run, answers, executor=executor, abandons=abandons)


def _step_here(loop: asyncio.AbstractEventLoop, run: Any) -> asyncio.Future[dict[str, Any]]:
    """The next step of a run that was stopped, on the loop's own thread. What is left of such a
    run returns at once. Python can end a daemon thread where a step gives its lock back, so the
    exit waits for the step, and none begins once that wait is over."""
    stepped: asyncio.Future[dict[str, Any]] = loop.create_future()
    try:
        with process().call_under_way():
            stepped.set_result(run.step())
    except Exception as exc:
        stepped.set_exception(exc)
    return stepped


def _next_step(
    loop: asyncio.AbstractEventLoop, pool: concurrent.futures.Executor, run: Any, stage: Stage
) -> asyncio.Future[dict[str, Any]]:
    """The run's next step, on the executor."""
    try:
        return run_at(loop, pool, stage, run.step, True)
    except RuntimeError:
        # A step releases Python's lock. Python waits for no daemon thread, so it could shut
        # down during a step on one and end the thread inside wasiverse. The call ends with
        # Python's own error there, and so does one that never started.
        if not process().main_thread_ended() or not python_waits_for_this_thread():
            raise
        if isinstance(run, StartsInFirstStep) and not run.has_started():
            raise
    # The main thread has ended: Python's executors take no more work, and the run is stopped.
    # A step may still have handed back output it had queued before it saw the stop. What is
    # left of a stopped run returns at once, so it is taken here, on the loop's own thread.
    run.cancel()
    return _step_here(loop, run)


async def _drain_step(
    pool: concurrent.futures.Executor,
    run: Any,
    in_flight: asyncio.Future[dict[str, Any]],
    stop: Callable[[], None],
) -> None:
    """`stop` a run its caller left, and wait until its step in flight ends. A step that still
    waits to begin waits for no place now."""

    def stop_now() -> None:
        stop()
        if isinstance(run, StartsInFirstStep):
            run.leave()
        hurry(pool, run.step)

    await drain(in_flight, stop_now)


# How often, in seconds, the wait for a sleep looks whether another thread stopped the program.
_LOOK_EVERY = 0.05


async def _sleep(
    loop: asyncio.AbstractEventLoop,
    pool: concurrent.futures.Executor,
    run: Any,
    seconds: float,
    *,
    abandons: bool,
) -> None:
    """Wait on the loop while the program sleeps, so that it holds none of the executor's
    threads. The step after waits for what is left when this ends early."""
    wakes_at = loop.time() + seconds
    try:
        while (left := wakes_at - loop.time()) > 0 and not run.is_cancelled():
            await asyncio.sleep(min(left, _LOOK_EVERY))
    except asyncio.CancelledError:
        # The caller of a session's turn leaves it as it would during a step.
        if abandons:
            run.cancel_leaving()
            # A close from elsewhere may have ended the turn as it slept, and it takes no answer
            # then. The caller's own cancel is raised all the same.
            with contextlib.suppress(Exception):
                run.answer_slept()
                in_flight = _next_step(loop, pool, run, Stage.ENDS)
                await drain(in_flight, run.cancel_leaving)
        raise
    run.answer_slept()


async def _drive_async(
    run: Any,
    answers: Answers,
    *,
    executor: concurrent.futures.Executor | None,
    abandons: bool,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    pool = executor if executor is not None else process().get_executor()
    stage = Stage.STARTS
    while True:
        try:
            in_flight = _next_step(loop, pool, run, stage)
        except RuntimeError:
            if not abandons:
                await drain(loop.create_task(_give_up_async(loop, pool, run, answers)), None)
            raise
        try:
            event = await asyncio.shield(in_flight)
        except asyncio.CancelledError:
            # A session's caller leaves its turn, and its owner ends the session as a leave
            # ends it, even when the step it waited for ends the turn.
            stop = run.cancel_leaving if abandons else run.cancel
            await _drain_step(pool, run, in_flight, stop)
            # A one-shot run's step may have handed back a file call, such as a close of its
            # exit, that the leave must still end; a session's owner ends its turn itself.
            if not abandons:
                await drain(loop.create_task(_give_up_async(loop, pool, run, answers)), None)
            raise
        except BaseException as exc:
            raise translate_native_error(exc) from None
        stage = Stage.GOES_ON
        kind = event["kind"]
        if kind == "done":
            output: dict[str, Any] = event["output"]
            return output
        try:
            if kind == "output":
                answers.output(event)
            elif kind == "raw":
                run.answer_raw(answers.raw(bytes(event["request"])))
            elif kind == "fs":
                await _answer_file_async(run, answers, event["request"])
            elif kind == "sleep":
                await _sleep(loop, pool, run, event["seconds"], abandons=abandons)
            elif kind in ("gate", "tool") and answers.tools is not None:
                try:
                    await answers.tools.answer_async(run, event)
                except asyncio.CancelledError:
                    # The wait has answered the call itself.
                    if abandons:
                        # No file call is held, so stopping the program here ends the turn by the
                        # stop's row, which hands nothing over and runs no shutdown, and the turn
                        # ends `cancelled`.
                        await drain(loop.create_task(_stop_a_turn(loop, pool, run)), None)
                    raise
        except BaseException:
            # A session's turn is given up as it stands. Answering the call and stepping on could
            # let the turn end by its own ending, which hands its files over and runs the shutdown
            # after the caller has left.
            if not abandons:
                await drain(loop.create_task(_give_up_async(loop, pool, run, answers)), None)
            raise
