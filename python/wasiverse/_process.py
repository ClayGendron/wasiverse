"""Single owner of Python-side process state, locks, wasiverse instances, executors, the
open sessions the exit closes, the calls it stops, and fork hooks.

Documented lock acquisition order (never acquire out of order):
1. `_process.lock` (wasiverse map, executor, open session weakset)
2. Core locks inside `wasiverse._native` (`live_dirs -> cache -> ticker`)

Warning callbacks from `wasiverse-core` are dispatched after core releases all internal locks and
never acquire `_process.lock`.
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import concurrent.futures
import contextlib
import os
import threading
import time
import warnings
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from wasiverse._types import (
    Completed,
    DownloadFailed,
    NotDownloaded,
    NotSupported,
    PoolExhausted,
    SessionBusy,
    SessionEnded,
    SnapshotFailed,
    SnapshotMismatch,
    UnknownProgram,
    _default_async_places,
)

if TYPE_CHECKING:
    from wasiverse._drive import Watcher
    from wasiverse._session import Session

_P = ParamSpec("_P")
_T = TypeVar("_T")

# How long the exit waits for the calls on daemon threads to end. A stopped program ends
# in milliseconds. A call that waits on the caller's own code may never end, and one whose
# program is still being compiled ends only after the compile, so the exit goes on without them.
_EXIT_WAIT_S = 5.0
# How long it waits at least for the last of the caller's code to return, once no more starts.
_LAST_CODE_WAIT_S = 1.0
# How often a wait looks again. A loop that stops tells nobody.
_EXIT_LOOK_S = 0.05


def python_waits_for_this_thread() -> bool:
    """Whether Python waits for the calling thread before it shuts down. It waits for no daemon
    thread, and it ends or freezes one where the thread next takes Python's lock. The main
    thread of a forked child can be marked a daemon, and Python's exit runs on it."""
    thread = threading.current_thread()
    return not thread.daemon or thread is threading.main_thread()


# How long a program of an async call runs before it leaves its place to the next.
_LONG_S = 0.02


@dataclass(frozen=True, eq=False)
class _Job:
    """A call of `fn`, and the future its result goes to."""

    future: concurrent.futures.Future[Any]
    fn: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]

    def run(self) -> None:
        if not self.future.set_running_or_notify_cancel():
            return
        try:
            result = self.fn(*self.args, **self.kwargs)
        except BaseException as error:
            self.future.set_exception(error)
            # The error holds this frame, which would hold the future that holds the error.
            del self
        else:
            self.future.set_result(result)


class _Workers(concurrent.futures.Executor):
    """The threads that async calls run on. A job runs in one of `places`. One that has run for
    long leaves its place to the next and goes on beside it, so a few programs that compute to
    their time limits do not keep every other call waiting. As many again as there are places
    may do so.

    A thread that ends a job takes the next one itself, so that a busy server hands nothing from
    thread to thread. It holds an executor of threads and is none itself: Python loads that class
    with a hook it takes no more of once it exits, and a process may first import wasiverse then."""

    def __init__(self, places: int) -> None:
        self._places = places
        self._threads = concurrent.futures.ThreadPoolExecutor(
            max_workers=2 * places, thread_name_prefix="wasiverse-worker"
        )
        # The threads for the jobs that can wait for no place. It starts none until one comes.
        self._threads_beside = concurrent.futures.ThreadPoolExecutor(
            max_workers=places, thread_name_prefix="wasiverse-stop"
        )
        # Held for a few steps at a time, never over a call of another's code.
        self._lock = threading.Lock()
        self._waiting: collections.deque[_Job] = collections.deque()
        # When the job each thread runs began, by the thread.
        self._began: dict[int, float] = {}
        # The threads asked for, and those of them that have not looked for a job yet.
        self._asked = 0
        self._coming = 0
        # Whether a thread sleeps until the next job leaves its place.
        self._watched = False

    def submit(
        self, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> concurrent.futures.Future[_T]:
        future: concurrent.futures.Future[_T] = concurrent.futures.Future()
        job = _Job(future, fn, args, kwargs)
        with self._lock:
            self._waiting.append(job)
            try:
                self._see_to_those_waiting(time.monotonic())
            except BaseException:
                # Python takes no more jobs as it exits, and says so to whoever made this one.
                self._waiting.remove(job)
                raise
        return future

    def hurry(self, fn: Callable[..., Any]) -> None:
        """The call that `fn` is a job of was stopped. The job has little left to do, so if it
        still waits it now runs beside all others, and the call ends though each place and each
        thread is held."""
        with self._lock:
            job = next((job for job in self._waiting if job.fn == fn), None)
            if job is None:
                return
            # As Python exits it starts no more threads, and the job waits for one there is.
            with contextlib.suppress(RuntimeError):
                self._threads_beside.submit(job.run)
                self._waiting.remove(job)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        if cancel_futures:
            with self._lock:
                waiting = list(self._waiting)
                self._waiting.clear()
            for job in waiting:
                if job.future.cancel():
                    job.future.set_running_or_notify_cancel()
        self._threads.shutdown(wait, cancel_futures=cancel_futures)
        self._threads_beside.shutdown(wait, cancel_futures=cancel_futures)

    def _free(self, now: float) -> int:
        """How many places are free. The lock is held."""
        return self._places - sum(now - began < _LONG_S for began in self._began.values())

    def _see_to_those_waiting(self, now: float) -> None:
        """Ask for a thread when a job waits that one could take now, or once another job leaves
        its place. The lock is held."""
        if not self._waiting or self._asked == 2 * self._places:
            return
        if self._free(now) > self._coming or not (self._watched or self._coming):
            self._threads.submit(self._work)
            self._asked += 1
            self._coming += 1

    def _work(self) -> None:
        """Run jobs until none waits, or until none may start and another thread watches."""
        me = threading.get_ident()
        with self._lock:
            # An interrupt may have left a thread uncounted as it was asked for. One counted that
            # never comes would keep others from being asked for, so the counts err to this side.
            self._coming = max(0, self._coming - 1)
        while True:
            with self._lock:
                self._began.pop(me, None)
                now = time.monotonic()
                left_at = None
                if self._waiting and self._free(now) > 0:
                    job = self._waiting.popleft()
                    self._began[me] = now
                    # As Python exits it starts no more threads, and those there are take the jobs
                    # that wait. This one still runs the job it took.
                    with contextlib.suppress(RuntimeError):
                        self._see_to_those_waiting(now)
                elif self._waiting and not self._watched:
                    self._watched = True
                    held = (b for b in self._began.values() if now - b < _LONG_S)
                    left_at = min(held) + _LONG_S
                else:
                    self._asked = max(0, self._asked - 1)
                    return
            if left_at is not None:
                time.sleep(max(0.0, left_at - now))
                with self._lock:
                    self._watched = False
                continue
            job.run()
            # The next job may be long in coming, and this one holds what its call did.
            del job


def hurry(pool: concurrent.futures.Executor, fn: Callable[..., Any]) -> None:
    """Let `fn`, a job of a stopped call, wait for no place on `pool`. An executor of the caller's
    own has its own order."""
    if isinstance(pool, _Workers):
        pool.hurry(fn)


class _Process:
    """Process-wide singleton state container reset automatically after `os.fork()`."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._native_mod: Any = None
        self._front_doors: dict[
            tuple[str | None, str | None, bool, bool, str | None, bool], Any
        ] = {}
        self._executor: concurrent.futures.Executor | None = None
        # The open sessions, which the exit hook closes; a session's life is wasiverse's.
        self._sessions: weakref.WeakSet[Session] = weakref.WeakSet()
        # The clock that the waits on a tool or a gate read, a seam a check may set.
        self.clock: Callable[[], float] = time.monotonic
        self._catalog: Any = None
        self._tool_threads_running: int = 0
        self._warning_installed: bool = False
        # The process that installed the warning bridge; only it clears the bridge at its exit.
        self._warning_pid: int | None = None
        # The runs whose steps go on an executor. The end of the main thread stops them, and once
        # it has, one that begins stepping is stopped at once.
        self._async_runs: set[Any] = set()
        self._main_ended = False
        # The runs stepped on daemon threads. The exit stops them once every thread Python waits
        # for has ended.
        self._unwaited_runs: set[Any] = set()
        self._exiting = False
        # The calls under way on daemon threads, which the exit waits for. An async call is kept
        # as whether it can still end.
        self._unwaited_async_calls: list[Callable[[], bool]] = []
        self._unwaited_calls = 0
        self._call_ended = threading.Condition(self.lock)
        # The watcher for Ctrl-C that no call uses now. Only the main thread takes it or puts it
        # back, a signal's handler there among it, so each is one step of the list's own.
        self._watchers: list[Watcher] = []

    def kept_watcher(self) -> Watcher | None:
        """The watcher for Ctrl-C that no call uses, or None."""
        return self._watchers[0] if self._watchers else None

    def take_watcher(self, watcher: Watcher) -> None:
        """Keep `watcher` no more. Its new holder has it in hand first, so a signal's handler that
        raises between the two leaves no watcher that nothing holds."""
        if watcher in self._watchers:
            self._watchers.remove(watcher)

    def keep_watcher(self, watcher: Watcher) -> bool:
        """Keep `watcher` for the next call: whether it is kept."""
        if not self._watchers and not self._exiting:
            self._watchers.append(watcher)
        return watcher in self._watchers

    def load_native(self) -> Any:
        """Lazily import `wasiverse._native` and install the lock-free warning bridge once."""
        if self._native_mod is not None:
            return self._native_mod
        from wasiverse import _native as native

        with self.lock:
            self._native_mod = native
            if not self._warning_installed:
                native.native_set_warning_callback(_forward_core_warning)
                self._warning_installed = True
                self._warning_pid = os.getpid()
            if self._tool_threads_running > 0:
                native.native_set_tool_threads_delta(self._tool_threads_running)
        return native

    def catalog(self, parse: Callable[[], Any]) -> Any:
        """Return the parsed catalog, parsing it with `parse` on the first call in a process."""
        with self.lock:
            if self._catalog is None:
                self._catalog = parse()
            return self._catalog

    def reset_catalog(self) -> None:
        """Forget the parsed catalog, so a check that supplies another manifest is read afresh."""
        with self.lock:
            self._catalog = None

    def get_executor(self) -> concurrent.futures.Executor:
        """Return the process-owned worker pool of the async entries that are given no
        `executor=`, made at the first use. It has a place for each processor, at most 8."""
        with self.lock:
            if self._executor is None:
                self._executor = _Workers(_default_async_places())
            return self._executor

    def front_door(
        self,
        *,
        store: str | None,
        cache_dir: str | None,
        disable_cache: bool,
        pooling: bool = False,
        catalog: str | None = None,
        trust_copied_cache: bool = False,
    ) -> Any:
        """Return wasiverse over the store at `store`, else the one `$WASIVERSE_STORE`
        names, else the default one, kept for the process. It keeps instances ready in a pool
        only when `pooling` asks. `catalog`, as JSON, stands in for the built-in catalog.
        `trust_copied_cache` loads a cache copied from another folder or host."""
        native = self.load_native()
        store = store or os.environ.get("WASIVERSE_STORE") or None
        pooled = pooling
        key = (store, cache_dir, disable_cache, pooled, catalog, trust_copied_cache)
        with self.lock:
            door = self._front_doors.get(key)
            if door is None:
                try:
                    door = native.NativeWasiverse(
                        store=store,
                        cache_dir=cache_dir,
                        disable_cache=disable_cache,
                        pooling=pooled,
                        catalog=catalog,
                        trust_copied_cache=trust_copied_cache,
                    )
                except BaseException as exc:
                    raise translate_native_error(exc) from None
                self._front_doors[key] = door
            return door

    def register_session(self, session: Session) -> None:
        with self.lock:
            self._sessions.add(session)

    def unregister_session(self, session: Session) -> None:
        with self.lock:
            self._sessions.discard(session)

    def wait_session_ended(self, session: Session, backstop_s: float) -> str | None:
        """Wait until `session` has ended and return why, or `None` once `backstop_s` seconds
        have passed. A check waits on this, not on a clock, for wasiverse's timer to end an idle
        session; it applies no bound itself."""
        native = session._native
        if native is None:
            return session.ended_reason
        reason: str | None = native.wait_ended(backstop_s)
        return reason

    def adjust_tool_threads(self, delta: int) -> int:
        with self.lock:
            self._tool_threads_running = max(0, self._tool_threads_running + delta)
            native = self._native_mod
        if native is not None:
            return int(native.native_set_tool_threads_delta(delta))
        return self._tool_threads_running

    @contextlib.contextmanager
    def stepping(self, run: Any, *, asynchronous: bool) -> Iterator[None]:
        """Note that `run` steps where Python's exit must stop it: on an executor, or on a thread
        Python does not wait for."""
        runs = self._async_runs if asynchronous else self._unwaited_runs
        with self.lock:
            runs.add(run)
            stopped = self._main_ended if asynchronous else self._exiting
        try:
            if stopped:
                run.cancel()
            yield
        finally:
            with self.lock:
                runs.discard(run)

    def main_thread_ended(self) -> bool:
        """Whether the main thread has ended, so that no executor takes more work."""
        with self.lock:
            return self._main_ended

    def stop_async_runs(self) -> None:
        """Stop the runs that step on an executor, as the main thread ends. Python joins every
        executor's workers then, and a worker in a step of a run with no time limit never returns.
        Every such run is stopped, one awaited on a thread Python waits for included: Python
        takes no more work on any executor from here on, so no run could take its next step.

        Then wait a while for the async calls on daemon threads to end. The executors still take
        work during the wait, so each call ends as cancelled and lets go of what it holds. A call
        left on a loop that no longer runs can never end, so it is not waited for.

        A blocking call needs no executor, and Python can live for long after its main thread, as
        a server on another thread does. So blocking calls go on."""
        with self.lock:
            self._main_ended = True
            runs = list(self._async_runs)
        _cancel_each(runs)
        self._wait_while(
            lambda: any(can_end() for can_end in self._unwaited_async_calls),
            time.monotonic() + _EXIT_WAIT_S,
        )

    def _wait_while(self, busy: Callable[[], bool], until: float) -> None:
        """Wait until `busy` is false, or until the clock is at `until`. Ctrl-C ends the wait and
        nothing else: an error raised here would make Python skip its own waits."""
        try:
            with self._call_ended:
                while busy() and (left := until - time.monotonic()) > 0:
                    self._call_ended.wait(min(left, _EXIT_LOOK_S))
        except KeyboardInterrupt:
            pass

    @contextlib.contextmanager
    def call_under_way(self, *, closes: bool = False) -> Iterator[None]:
        """Mark a blocking call as under way on this thread, for its whole length.

        Python freezes or ends a thread it does not wait for where the thread next takes
        Python's lock, with the call's files unsaved and its session open. So the exit waits for
        the calls on such threads, and a call begun on one after that is refused. One that only
        `closes` something is let through, since refusing it would close nothing. A thread Python
        waits for needs none of this."""
        if python_waits_for_this_thread():
            yield
            return
        with self.lock:
            if self._exiting and not closes:
                raise RuntimeError(_NO_NEW_CALL)
            self._unwaited_calls += 1
        try:
            yield
        finally:
            with self._call_ended:
                self._unwaited_calls -= 1
                self._call_ended.notify_all()

    @contextlib.contextmanager
    def async_call_under_way(self) -> Iterator[None]:
        """Mark an async call as under way, as `call_under_way` does a blocking one. The end of
        the main thread is the end of the executors its steps need, so one is refused from then."""
        if python_waits_for_this_thread():
            yield
            return
        can_end = asyncio.get_running_loop().is_running
        with self.lock:
            if self._main_ended:
                raise RuntimeError(_NO_NEW_CALL)
            self._unwaited_async_calls.append(can_end)
        try:
            yield
        finally:
            with self._call_ended:
                self._unwaited_async_calls.remove(can_end)
                self._call_ended.notify_all()

    def _stop_unwaited_calls(self, until: float) -> None:
        """Stop the runs on daemon threads, and wait for the calls there to end, so each lets go
        of what it holds while Python is whole."""
        with self.lock:
            self._exiting = True
            runs = list(self._unwaited_runs)
        _cancel_each(runs)
        self._wait_while(lambda: self._unwaited_calls > 0, until)

    def _end_callers_code(self, until: float) -> None:
        """Let native code start no more of the caller's code on any other thread, and wait for
        what is under way. Python 3.12 and older end a daemon thread by unwinding its stack, and
        the process aborts when native code is below the caller's on it."""
        native = self._native_mod
        if native is not None:
            native.native_end_callers_code()
            self._wait_while(native.native_callers_code_under_way, until)

    def shutdown_all(self) -> None:
        """What Python's exit does once every thread it waits for has ended: stop the calls on
        daemon threads, close the open sessions, and let go of the rest."""
        until = time.monotonic() + _EXIT_WAIT_S
        self._stop_unwaited_calls(until)
        with self.lock:
            sessions = list(self._sessions)
            self._sessions.clear()
            executors = [] if self._executor is None else [self._executor]
            self._executor = None
            native = self._native_mod if self._warning_pid == os.getpid() else None
        try:
            for s in sessions:
                try:
                    # A daemon thread may be in this session's shutdown, in a mount's method
                    # that never returns.
                    s._close(within_s=max(0.0, until - time.monotonic()))
                except Exception:
                    pass
        finally:
            # A close waits for a turn's step, and the step may be in the caller's code. So that
            # code goes on until the sessions are closed.
            self._end_callers_code(max(until, time.monotonic() + _LAST_CODE_WAIT_S))
        while (watcher := self.kept_watcher()) is not None:
            self.take_watcher(watcher)
            watcher.close()
        for ex in executors:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        if native is not None:
            try:
                native.native_set_warning_callback(None)
            except Exception:
                pass


_NO_NEW_CALL = "cannot start a call on a daemon thread as Python exits"


def _cancel_each(runs: list[Any]) -> None:
    for run in runs:
        try:
            run.cancel()
        except Exception:
            pass


def _forward_core_warning(category: str, message: str) -> None:
    warnings.warn(f"[{category}] {message}", RuntimeWarning, stacklevel=2)


def _translate_snapshot_failed(exc: BaseException, msg: str) -> SnapshotFailed:
    args = exc.args
    if len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str):
        detail, reason = args[0], args[1]
        completed: Completed | None = None
        if len(args) >= 3 and isinstance(args[2], dict):
            d = args[2]
            completed = Completed(
                exit_code=d["exit_code"],
                stdout=bytes(d["stdout"]),
                stderr=bytes(d["stderr"]),
                stopped=d["stopped"],
                fuel_used=d["fuel_used"],
            )
            if completed.stopped is not None and reason not in ("open file", "exit"):
                reason = "stopped"
        return SnapshotFailed(detail, reason=reason, completed=completed)
    reason = "error"
    detail = msg
    if msg.startswith("snapshot failed (") and "): " in msg:
        sep = msg.index("): ")
        reason = msg[len("snapshot failed (") : sep].replace("_", " ")
        detail = msg[sep + 3 :]
    elif "open file" in msg.lower() or "open descriptor" in msg.lower():
        reason = "open file"
    return SnapshotFailed(detail, reason=reason, completed=None)


def translate_native_error(exc: BaseException) -> BaseException:
    """Translate `_native` exception classes into public `wasiverse` exception types."""
    # Every native error is an `Exception`. A coroutine closed as the interpreter ends sees a
    # `GeneratorExit` here, and the import below would fail by then.
    if _STATE._native_mod is None or not isinstance(exc, Exception):
        return exc
    from wasiverse import _native as native

    msg = str(exc)
    if isinstance(exc, native.NativeArtifactsMissing):
        return NotDownloaded(msg)
    if isinstance(exc, native.NativeDownloadFailed):
        return DownloadFailed(msg)
    if isinstance(exc, native.NativeSnapshotMismatch):
        return SnapshotMismatch(msg)
    if isinstance(exc, native.NativeUnknownProgram):
        return UnknownProgram(msg)
    if isinstance(exc, native.NativeNotSupported):
        return NotSupported(msg)
    if isinstance(exc, native.NativePoolExhausted):
        return PoolExhausted(msg)
    if isinstance(exc, native.NativeSnapshotFailed):
        return _translate_snapshot_failed(exc, msg)
    if isinstance(exc, native.NativeSessionEnded):
        return SessionEnded(msg)
    if isinstance(exc, native.NativeSessionBusy):
        return SessionBusy(msg)
    return exc


_STATE = _Process()


def process() -> _Process:
    """Return the single process-wide state owner."""
    return _STATE


def _reset_after_fork() -> None:
    """Give a forked child a state of its own. The native library and the warning bridge the
    parent installed are still in place in the child, so the child keeps them as they are:
    setting the bridge takes a lock, and a thread of the parent may have held it at the fork."""
    global _STATE
    parent = _STATE
    _STATE = _Process()
    while (watcher := parent.kept_watcher()) is not None:
        parent.take_watcher(watcher)
        watcher.close(forked=True)
    _STATE._native_mod = parent._native_mod
    if _STATE._native_mod is not None:
        _STATE._native_mod.native_forget_callers_code()
    _STATE._warning_installed = parent._warning_installed
    _STATE._warning_pid = parent._warning_pid


def _stop_async_runs() -> None:
    _STATE.stop_async_runs()


def _install_process_hooks() -> None:
    atexit.register(lambda: _STATE.shutdown_all())
    # Python joins the executors' workers as the main thread ends, before atexit's handlers run,
    # from a hook the executors' module adds when it is imported. Hooks added there run last
    # first, so the runs are stopped before that join. The hook is not public, and where it is
    # missing the exit is left as it was. Once the main thread has ended Python takes no more
    # hooks, and importing the executors' module raises as it adds its own, so a first import
    # of wasiverse that late adds none.
    register_before_join = getattr(threading, "_register_atexit", None)
    if callable(register_before_join):
        try:
            import concurrent.futures.thread  # noqa: F401

            register_before_join(_stop_async_runs)
        except RuntimeError:
            pass
    register_at_fork = getattr(os, "register_at_fork", None)
    if callable(register_at_fork):
        register_at_fork(after_in_child=_reset_after_fork)


_install_process_hooks()
