"""The caller's tools in wasiverse.

Wasiverse reads each tool request, checks it against the tool's schema and the run's limits,
answers `list`, decides whether a call may start, and keeps the record. It hands this module each
call that passes: first to the gate, then to the tool. Each runs as the caller's Python callable,
on the run's tool thread or on the caller's event loop, for as long as wasiverse's
`wait_limit()` allows. A call still running then is answered timed out or cancelled, left to
finish, and reported to wasiverse's `running_calls()` when it does.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import inspect
import json
import queue
import threading
import weakref
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from wasiverse import _tool_schema
from wasiverse._process import process

if TYPE_CHECKING:
    from wasiverse.tools import Tool, ToolCall, ToolRecord

_SLICE_S = 0.01  # how often a waiting call looks at its cancel and its limit
_LOOP_THREAD = "wasiverse-tool--loop"  # no tool name starts with "-": no tool thread has it


def descriptors(tools: tuple[Tool, ...] | None) -> list[dict[str, Any]] | None:
    """The tools as wasiverse takes them: each one's name, description, schemas, time
    limit and hints."""
    if tools is None:
        return None
    return [
        {
            "name": t.name,
            "description": t.description,
            "input_schema": json.dumps(t._input_schema),
            "output_schema": None if t._output_schema is None else json.dumps(t._output_schema),
            "validates_input": t.validates_input,
            "timeout_s": t.timeout_s,
            "hints": [t.read_only, t.destructive, t.idempotent, t.open_world],
        }
        for t in tools
    ]


def record(raw: Mapping[str, Any] | None) -> ToolRecord | None:
    """Wasiverse's record of the tool requests, as Python's `ToolRecord`."""
    from wasiverse.tools import ToolOutcome, ToolRecord

    if raw is None:
        return None
    outcomes = tuple(
        ToolOutcome(
            seq=o["seq"],
            op=o["op"],
            tool=o["tool"],
            outcome=o["outcome"],
            message=o["message"],
            request_bytes=o["request_bytes"],
            response_bytes=o["response_bytes"],
            fault=o["fault"],
            abandoned=o["abandoned"],
        )
        for o in raw["outcomes"]
    )
    return ToolRecord(
        requests=raw["requests"],
        outcomes=outcomes,
        unlisted=raw["unlisted"],
        abandoned=raw["abandoned"],
    )


def _described(e: BaseException) -> str:
    """An exception's type name and the first line of its text, for the record's fault. Total
    over `BaseException`: a `__str__` that raises gives the name alone."""
    try:
        name = type.__dict__["__name__"].__get__(type(e))
        if type(name) is not str:
            name = "an exception"
    except BaseException:
        name = "an exception"
    try:
        text = str(e)
        if type(text) is not str:
            return name
        lines = str.splitlines(str.strip(text))
    except BaseException:
        return name
    return f"{name}: {lines[0]}" if lines else name


def _is_async_fn(fn: Any) -> bool:
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)


class _Outcome:
    """How a gate or a tool came out, as wasiverse is answered with it."""

    __slots__ = ("args", "method")

    def __init__(self, method: str, *args: Any) -> None:
        self.method, self.args = method, args

    def answer(self, run: Any) -> None:
        getattr(run, self.method)(*self.args)


class _Left(_Outcome):
    """A gate or a tool raised an exception that ends a program, `KeyboardInterrupt` or
    `SystemExit`. It is no answer: the caller's own call raises it, and the run ends there."""

    __slots__ = ("raised",)

    def __init__(self, raised: BaseException) -> None:
        super().__init__("")
        self.raised = raised

    def answer(self, run: Any) -> None:
        raise self.raised


def _gate_outcome(verdict: Any) -> _Outcome:
    if verdict is None or verdict is True:
        return _Outcome("answer_gate", True)
    if verdict is False:
        return _Outcome("answer_gate", False)
    why = f"TypeError: the gate returned {type(verdict).__name__}, not None or a bool"
    return _Outcome("answer_gate", False, None, why)


def _gate_raised(e: BaseException) -> _Outcome:
    from wasiverse.tools import ToolError

    if isinstance(e, (KeyboardInterrupt, SystemExit)):
        return _Left(e)
    if isinstance(e, ToolError):
        try:
            return _Outcome("answer_gate", False, _text(e))
        except BaseException as inner:
            return _Outcome("answer_gate", False, None, _described(inner))
    return _Outcome("answer_gate", False, None, _described(e))


def _tool_raised(e: BaseException) -> _Outcome:
    from wasiverse.tools import ToolDenied, ToolError

    if isinstance(e, (KeyboardInterrupt, SystemExit)):
        return _Left(e)
    if isinstance(e, ToolError):
        denied = isinstance(e, ToolDenied)
        try:
            return _Outcome("answer_tool_failed", denied, _text(e))
        except BaseException as inner:
            return _Outcome("answer_tool_failed", denied, None, _described(inner))
    return _Outcome("answer_tool_failed", False, None, _described(e))


def _text(e: BaseException) -> str:
    """A ToolError's own text as a plain str; raises whatever its `__str__` raises."""
    text = str(e)
    return text if type(text) is str else str.__str__(text)


class _ToolLoop:
    """The event loop an awaitable that a synchronous run's gate or tool returns is awaited on:
    one private loop, started at the first awaitable on a daemon thread that owns its whole
    life. A session keeps one across its turns, so a tool's loop-bound resources live on."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _get(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None:
                return self._loop
            loop = asyncio.new_event_loop()
            thread = threading.Thread(
                target=self._serve, args=(loop,), name=_LOOP_THREAD, daemon=True
            )
            process().adjust_tool_threads(1)
            try:
                thread.start()
            except BaseException:
                process().adjust_tool_threads(-1)
                loop.close()
                raise
            self._loop, self._thread = loop, thread
            return loop

    @staticmethod
    def _serve(loop: asyncio.AbstractEventLoop) -> None:
        """Run the loop until it is stopped, then cancel what is left, run it down and close."""
        try:
            try:
                loop.run_forever()
            except BaseException:
                pass
            finally:
                try:
                    try:
                        tasks = asyncio.all_tasks(loop)
                        for task in tasks:
                            task.cancel()
                        if tasks:
                            gathered = asyncio.gather(*tasks, return_exceptions=True)
                            loop.run_until_complete(gathered)
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    finally:
                        loop.close()
                except BaseException:
                    pass
        finally:
            process().adjust_tool_threads(-1)

    def run(self, awaitable: Any, call: _Call) -> Any:
        """Await `awaitable` on the loop from the call's thread, and give what it gives; a call
        answered without it cancels it."""

        async def wrapper() -> Any:
            call.task = asyncio.current_task()
            if call.abandoned:
                raise asyncio.CancelledError
            return await awaitable

        try:
            loop = self._get()
            call.loop = loop
            future = asyncio.run_coroutine_threadsafe(wrapper(), loop)
        except BaseException:
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            raise
        return future.result()

    def close(self) -> None:
        """Stop the private loop, never waiting: its thread runs it down. Never raises."""
        try:
            loop, thread = self._loop, self._thread
            if loop is not None and thread is not None and thread.is_alive():
                loop.call_soon_threadsafe(loop.stop)
        except BaseException:
            pass


class _ToolThread:
    """The thread that runs the calls of one run or turn, one after another. To start a thread
    takes longer than all else a short call does."""

    def __init__(self) -> None:
        self._calls: collections.deque[Callable[[], None] | None] = collections.deque()
        self._more: queue.SimpleQueue[object] = queue.SimpleQueue()
        # A signal's handler can keep the owner from closing this. The thread is woken then too,
        # as the owner lets go, with no Python code that a handler could raise in.
        me = weakref.ref(self, self._more.put)
        thread = threading.Thread(
            target=self._serve,
            args=(me, self._calls, self._more),
            name="wasiverse-tool-call",
            daemon=True,
        )
        thread.start()

    @staticmethod
    def _serve(
        me: Callable[[], object],
        calls: collections.deque[Callable[[], None] | None],
        more: queue.SimpleQueue[object],
    ) -> None:
        """Run each call. Another thread can raise an exception in this one, as some helpers do to
        end a tool that takes too long, and one may come only after its tool has returned. So a
        call leaves the line once it is done, and is asked again if it was cut short."""
        while True:
            try:
                while calls:
                    call = calls[0]
                    if call is None:
                        return
                    call()
                    del call  # and what it holds, before the wait for the next one
                    calls.popleft()
                if me() is None:
                    return
                more.get()
            except BaseException:
                pass

    def run(self, call: Callable[[], None]) -> None:
        self._calls.append(call)
        self._more.put(None)

    def holds(self, call: Callable[[], None]) -> bool:
        """Whether `call` waits or runs."""
        return call in self._calls

    def close(self) -> None:
        """End the thread once the call it runs has ended, without waiting for either."""
        self._calls.append(None)
        self._more.put(None)


class _Call:
    """One gate or tool call on the run's tool thread, in a copy of the caller's context. A call
    the run stops waiting for is abandoned: it keeps the thread and runs to its end, its result
    is dropped, and wasiverse hears when it ends."""

    def __init__(self, running: Any) -> None:
        self._running = running
        self._lock = threading.Lock()
        self.filled = threading.Event()
        self.outcome: _Outcome | None = None
        self.began = False
        self.finished = False
        self.abandoned = False
        self.task: Any = None  # the task an awaitable runs as, on the tool loop
        self.loop: Any = None

    def start(self, work: Callable[[], _Outcome], thread: _ToolThread) -> None:
        context = contextvars.copy_context()

        def target() -> None:
            # Asked again after it was cut short, it does what is left, and runs no tool twice.
            if not self.began:
                self.began = True
                try:
                    self.outcome = context.run(work)
                except BaseException as e:
                    self.outcome = _Outcome("answer_tool_failed", False, None, _described(e))
            if self.outcome is None:
                self.outcome = _Outcome("answer_tool_failed", False, None, "it was interrupted")
            self.filled.set()
            with self._lock:
                if self.finished:
                    return
                self.finished = True
                if self.abandoned:
                    self._running.ended()
            process().adjust_tool_threads(-1)

        process().adjust_tool_threads(1)
        try:
            thread.run(target)
        except BaseException:
            # A signal's handler raised, and the thread may have the call all the same. A tool that
            # has not begun is not run, and what is left of the call counts its end.
            self.began = True
            if not thread.holds(target) and not self.finished:
                process().adjust_tool_threads(-1)
            raise

    def abandon(self, run: Any, answer: str) -> bool:
        """Answer the run `answer` (timeout or cancelled) and leave the call running, unless it
        has filled its result already. Done under the lock the call's end takes, so the front
        door counts the call before it hears that the call ended."""
        try:
            with self._lock:
                if self.finished or self.filled.is_set():
                    return False
                # Left running even when the answer is refused: a close from another thread that
                # took the turn over answered the call itself, as this answer would have.
                self.abandoned = True
                getattr(run, answer)()
        finally:
            task, loop = self.task, self.loop
            if self.abandoned and task is not None and loop is not None:
                try:
                    loop.call_soon_threadsafe(task.cancel)
                except BaseException:
                    pass
        return True


_Work = tuple[Callable[[], Any], Callable[[Any], _Outcome], Callable[[BaseException], _Outcome]]


class DoorTools:
    """Runs the gate and the tool of each call of one run or turn, each within the wait the
    wasiverse allows."""

    def __init__(
        self,
        tools: tuple[Tool, ...],
        gate: Callable[[ToolCall], Any] | None,
        *,
        cancel: threading.Event | None,
        tool_loop: _ToolLoop | None = None,
    ) -> None:
        self._by_name = {t.name: t for t in tools}
        self._gate = gate
        self._running: Any = None
        self._parent = cancel
        self._cancelled = threading.Event()
        self._owns_loop = tool_loop is None
        self._loop = _ToolLoop() if tool_loop is None else tool_loop
        self._thread: _ToolThread | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    def close(self) -> None:
        """Stop the calls waiting, and end the tool thread and a tool loop of the run's own.
        Never raises."""
        self._cancelled.set()
        self._leave_the_thread()
        if self._owns_loop:
            self._loop.close()
        for task in list(self._tasks):
            try:
                task.cancel()
            except BaseException:
                pass

    def cancel(self) -> None:
        """Answer the call that waits, and any after it, as cancelled. Never raises."""
        self._cancelled.set()

    def _start(self, call: _Call, work: Callable[[], _Outcome]) -> None:
        if self._thread is None:
            self._thread = _ToolThread()
        call.start(work, self._thread)

    def _abandon(self, call: _Call, run: Any, answer: str) -> bool:
        """Leave `call` running, and the thread to it: the next call gets another."""
        try:
            return call.abandon(run, answer)
        finally:
            if call.abandoned:
                self._leave_the_thread()

    def _leave_the_thread(self) -> None:
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.close()

    def _is_cancelled(self) -> bool:
        return self._cancelled.is_set() or (self._parent is not None and self._parent.is_set())

    def _work(self, event: Mapping[str, Any]) -> _Work | _Outcome:
        """What the event asks to run, how its value is answered, and how a raise is; or the
        answer at once, for a keyword a bound function fixes."""
        from wasiverse.tools import ToolCall

        t = self._by_name[str(event["tool"])]
        if "unreadable" in event:
            message = f"{t.name}: its arguments cannot be read: {event['unreadable']}"
            return _Outcome("answer_ended", "invalid_arguments", message, None, False)
        args: dict[str, Any] = event["arguments"]
        # An open schema lets a bound keyword through. It is refused as unknown here, before
        # the gate is asked, so no gate judges a value the tool would never be given.
        for k in args:
            if k in t._fixed:
                message = (
                    f"{t.name}: {_tool_schema._where(None)}: unknown argument "
                    f"{_tool_schema._echo(k)}"
                )
                return _Outcome("answer_ended", "invalid_arguments", message, None, False)
        if event["kind"] == "gate":
            gate = self._gate
            if gate is None:
                return _Outcome("answer_gate", True)
            call = ToolCall(int(event["seq"]), t, args, int(event["request_bytes"]))
            return (lambda: gate(call)), _gate_outcome, _gate_raised
        return (lambda: t.fn(**args)), (lambda v: _Outcome("answer_tool", v)), _tool_raised

    def _calls_of(self, run: Any) -> Any:
        if self._running is None:
            self._running = run.running_calls()
        return self._running

    def answer_sync(self, run: Any, event: Mapping[str, Any]) -> None:
        """Run the event's gate or tool on the run's tool thread and answer it, or answer it
        timed out or cancelled once the run stops waiting."""
        self._calls_of(run)
        work = self._work(event)
        if isinstance(work, _Outcome):
            work.answer(run)
            return
        fn, valued, raised = work
        limit = run.wait_limit()
        clock = process().clock
        until = None if limit is None else clock() + limit
        call = _Call(self._running)

        def body() -> _Outcome:
            try:
                value = fn()
                if inspect.isawaitable(value):
                    value = self._loop.run(value, call)
            except BaseException as e:
                return raised(e)
            return valued(value)

        try:
            self._start(call, body)
        except Exception as e:
            _tool_failed_to_start(run, event, e)
            return
        while True:
            pause = _SLICE_S if until is None else max(0.0, min(_SLICE_S, until - clock()))
            if call.filled.wait(pause):
                break
            if self._is_cancelled():
                if self._abandon(call, run, "answer_cancelled"):
                    return
                break
            if until is not None and clock() >= until:
                if self._abandon(call, run, "answer_timeout"):
                    return
                break
        assert call.outcome is not None
        call.outcome.answer(run)

    async def answer_async(self, run: Any, event: Mapping[str, Any]) -> None:
        """Answer the event: an async gate or tool as a task on the caller's loop, any other
        on the run's tool thread, each within the wait wasiverse allows."""
        self._calls_of(run)
        work = self._work(event)
        if isinstance(work, _Outcome):
            work.answer(run)
            return
        fn, valued, raised = work
        target = self._gate if event["kind"] == "gate" else self._by_name[str(event["tool"])].fn
        if not _is_async_fn(target):
            await self._threaded(run, event, fn, valued, raised)
            return
        limit = run.wait_limit()

        async def body() -> _Outcome:
            try:
                value = fn()
                if inspect.isawaitable(value):
                    value = await value
            except BaseException as e:
                return raised(e)
            return valued(value)

        task = asyncio.get_running_loop().create_task(body())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        try:
            how = await self._awaited(task, limit)
        except asyncio.CancelledError:
            # The caller's task was cancelled: the call is answered cancelled and left to end,
            # as one that outlived its wait is.
            try:
                run.answer_cancelled()
            except Exception:
                pass
            else:
                task.add_done_callback(lambda _t: self._running.ended())
            task.cancel()
            raise
        if how is None:
            task.result().answer(run)
            return
        try:
            getattr(run, how)()
        finally:
            # Left running even when the answer is refused: a close from another thread that
            # took the turn over answered the call itself, as this answer would have.
            task.add_done_callback(lambda _t: self._running.ended())
            task.cancel()

    async def _awaited(self, waiting: asyncio.Future[Any], limit: float | None) -> str | None:
        """Wait for `waiting` within `limit` seconds, looking at the turn's cancel in slices, so
        a session closed from another thread ends the wait though nothing else bounds it. `None`
        once it is done; else how the call is answered."""
        clock = process().clock
        until = None if limit is None else clock() + limit
        while True:
            pause = _SLICE_S if until is None else max(0.0, min(_SLICE_S, until - clock()))
            done, _ = await asyncio.wait({waiting}, timeout=pause)
            if done:
                return None
            if self._is_cancelled():
                return "answer_cancelled"
            if until is not None and clock() >= until:
                return "answer_timeout"

    async def _threaded(
        self,
        run: Any,
        event: Mapping[str, Any],
        fn: Callable[[], Any],
        valued: Callable[[Any], _Outcome],
        raised: Callable[[BaseException], _Outcome],
    ) -> None:
        loop = asyncio.get_running_loop()
        filled: asyncio.Future[None] = loop.create_future()
        call = _Call(self._running)

        def body() -> _Outcome:
            try:
                value = fn()
                if inspect.isawaitable(value):
                    value = self._loop.run(value, call)
                out = valued(value)
            except BaseException as e:
                out = raised(e)
            try:
                loop.call_soon_threadsafe(_set_once, filled)
            except RuntimeError:  # the caller's loop has closed: nobody waits for the answer
                pass
            return out

        limit = run.wait_limit()
        try:
            self._start(call, body)
        except Exception as e:
            _tool_failed_to_start(run, event, e)
            return
        try:
            how = await self._awaited(filled, limit)
        except asyncio.CancelledError:
            self._abandon(call, run, "answer_cancelled")
            raise
        # The thread wakes the loop just before it records its outcome: a woken loop has its
        # answer coming, and waits the moment for it rather than calling the call timed out.
        if how is None or call.filled.wait(0) or not self._abandon(call, run, how):
            call.filled.wait()
            assert call.outcome is not None
            call.outcome.answer(run)


def _set_once(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def _tool_failed_to_start(run: Any, event: Mapping[str, Any], e: Exception) -> None:
    """A thread that could not start (the system's limit): the gate fails closed, the tool
    fails as an internal error, each with the reason kept in the record."""
    if event["kind"] == "gate":
        run.answer_gate(False, None, _described(e))
    else:
        run.answer_tool_failed(False, None, _described(e))
