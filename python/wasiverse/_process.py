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
import enum
import os
import sys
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


@dataclass(eq=False)
class _Job:
    """A call of `fn`, and the future its result goes to."""

    future: concurrent.futures.Future[Any]
    fn: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    taken: bool = False

    def take(self) -> bool:
        """Whether nothing took the job before. An interrupt can leave a job in two lines, and
        it runs once. The lock of its pool is held."""
        first, self.taken = not self.taken, True
        return first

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


class Stage(enum.Enum):
    """What a job is to the call it steps."""

    STARTS = enum.auto()
    """It starts the call."""
    GOES_ON = enum.auto()
    """The call is under way, and goes on after its caller answered it or its sleep ended."""
    ENDS = enum.auto()
    """The call was stopped, and has little left to do."""


# How many jobs of calls under way may go ahead in a row while a call waits to start. So programs
# that call back without end do not keep every other call from starting until their time is up.
_MOST_AHEAD = 16

# Python 3.11's executor keeps the job of a thread that did not start. The next thread runs it
# beside its own, and the executor counts one idle thread too many from then on.
_MISCOUNTS_A_THREAD_NOT_STARTED = sys.version_info < (3, 12)


class _Workers(concurrent.futures.Executor):
    """The threads that async calls run on. A job runs in one of `places`. One that has run for
    long leaves its place to the next and goes on beside it, so a few programs that compute to
    their time limits do not keep every other call waiting.

    A call starts only while fewer than twice as many jobs run as there are places. One under way
    goes ahead of those yet to start and waits for a place alone. Its time limit runs, and it
    would be stopped behind programs that compute to the end of theirs. A stopped call waits for
    no place.

    A thread that ends a job takes the next one itself, so that a busy server hands nothing from
    thread to thread. It holds an executor of threads and is none itself: Python loads that class
    with a hook it takes no more of once it exits, and a process may first import wasiverse then."""

    def __init__(self, places: int) -> None:
        self._places = places
        self._threads = self._new_threads()
        # The threads that came for a job of the executor above, and those of the executors
        # before it that had not ended when last looked at.
        self._came: set[threading.Thread] = set()
        self._leaving: list[threading.Thread] = []
        # Held for a few steps at a time, never over a call of another's code.
        self._lock = threading.Lock()
        # The jobs that wait, by their stage.
        self._starting: collections.deque[_Job] = collections.deque()
        self._going_on: collections.deque[_Job] = collections.deque()
        self._ending: collections.deque[_Job] = collections.deque()
        # How many calls under way went ahead in a row of one that waits to start.
        self._went_ahead = 0
        # When the job each thread runs in a place began, by the thread.
        self._began: dict[int, float] = {}
        # How many jobs of stopped calls run. No more do at once than there are places.
        self._ends = 0
        # The threads that look for jobs or run them, and those asked for that have not come yet.
        self._there = 0
        self._coming = 0
        # Whether a thread sleeps until the next job leaves its place.
        self._watched = False
        self._is_shut_down = False

    def submit(
        self, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> concurrent.futures.Future[_T]:
        return self.submit_at(Stage.STARTS, fn, *args, **kwargs)

    def submit_at(
        self, stage: Stage, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> concurrent.futures.Future[_T]:
        """Submit a job that is at `stage` of its call."""
        future: concurrent.futures.Future[_T] = concurrent.futures.Future()
        job = _Job(future, fn, args, kwargs)
        line = self._ending
        if stage is not Stage.ENDS:
            line = self._starting if stage is Stage.STARTS else self._going_on
        with self._lock:
            line.append(job)
            try:
                self._see_to_those_waiting(time.monotonic())
            except BaseException as error:
                # When the system refuses one more thread, one that is there takes the job. As
                # Python exits it takes no more jobs, and says so to whoever made this one.
                refused = isinstance(error, RuntimeError) and not self._takes_no_more()
                if not (refused and self._there):
                    line.remove(job)
                    raise
        return future

    @staticmethod
    def _new_threads() -> concurrent.futures.ThreadPoolExecutor:
        # It starts a thread only as one is asked for below, so it needs no limit of its own.
        return concurrent.futures.ThreadPoolExecutor(
            max_workers=sys.maxsize, thread_name_prefix="wasiverse-worker"
        )

    def _renew_threads(self) -> None:
        """Ask the next threads of a new executor. Each thread of the old one ends once no job
        is left for it: an idle one now, and one at work after the jobs it finds. Python's exit
        waits for them as before, since it knows every executor's threads. The lock is held."""
        if self._takes_no_more():
            return
        old, self._threads = self._threads, self._new_threads()
        self._leaving = [t for t in (*self._leaving, *self._came) if t.is_alive()]
        self._came = set()
        old.shutdown(wait=False)

    def hurry(self, fn: Callable[..., Any]) -> None:
        """The call that `fn` is a job of was stopped. If the job still waits it now runs beside
        all others, and the call ends though every place is held. It takes the lock, so it is
        never called where a signal's handler or a collected object's last method may run."""
        with self._lock:
            for line in (self._going_on, self._starting):
                job = next((job for job in line if job.fn == fn), None)
                if job is not None:
                    # An interrupt between the two leaves the job in both lines, and in none
                    # it would be lost.
                    self._ending.append(job)
                    line.remove(job)
                    # As Python exits it starts no more threads, and the job waits for one there
                    # is, as it does when the system refuses one.
                    with contextlib.suppress(RuntimeError):
                        self._see_to_those_waiting(time.monotonic())
                    return

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        waiting: list[_Job] = []
        with self._lock:
            # No executor takes this one's place from here on.
            self._is_shut_down = True
            threads = self._threads
            if cancel_futures:
                lines = (self._ending, self._going_on, self._starting)
                waiting = [job for line in lines for job in line if job.take()]
                for line in lines:
                    line.clear()
        for job in waiting:
            if job.future.cancel():
                job.future.set_running_or_notify_cancel()
        threads.shutdown(wait, cancel_futures=cancel_futures)
        if wait:
            # The threads of the executors before the last end after the jobs they run.
            with self._lock:
                others = [*self._leaving, *self._came]
            for thread in others:
                if thread is not threading.current_thread():
                    thread.join()

    def _takes_no_more(self) -> bool:
        """Whether the threads were shut down, or will be, since Python exits."""
        return self._is_shut_down or process()._main_ended

    def _free(self, now: float) -> int:
        """How many places are free. The lock is held."""
        return self._places - sum(now - began < _LONG_S for began in self._began.values())

    def _may_take_a_place(self) -> int:
        """How many jobs wait that free places would let run. The lock is held."""
        may_start = max(0, 2 * self._places - len(self._began))
        return len(self._going_on) + min(len(self._starting), may_start)

    def _see_to_those_waiting(self, now: float) -> None:
        """Ask for a thread when a job waits that one could take now, or once another job leaves
        its place. The lock is held."""
        if not (self._starting or self._going_on or self._ending):
            return
        for_places = self._may_take_a_place()
        free = max(0, self._free(now)) if for_places else 0
        ready = min(len(self._ending), self._places - self._ends) + min(for_places, free)
        watch = for_places and not free and not (self._watched or self._coming)
        if ready > self._coming or watch:
            try:
                self._threads.submit(self._work)
            except BaseException:
                if _MISCOUNTS_A_THREAD_NOT_STARTED:
                    self._renew_threads()
                raise
            self._coming += 1

    def _next_job(self, now: float) -> tuple[_Job, bool] | None:
        """The job a thread may take now, and whether it runs in a place. The lock is held."""
        if self._ending and self._ends < self._places:
            return self._ending.popleft(), False
        if not self._may_take_a_place() or self._free(now) <= 0:
            return None
        may_start = bool(self._starting) and len(self._began) < 2 * self._places
        if may_start and (not self._going_on or self._went_ahead >= _MOST_AHEAD):
            self._went_ahead = 0
            return self._starting.popleft(), True
        self._went_ahead = self._went_ahead + 1 if may_start else 0
        return self._going_on.popleft(), True

    def _work(self) -> None:
        """Run jobs until none waits, or until none may start and another thread watches."""
        me = threading.get_ident()
        with self._lock:
            self._came.add(threading.current_thread())
            self._there += 1
            # An interrupt may have left a thread uncounted as it was asked for. One counted that
            # never comes would keep others from being asked for, so the count errs to this side.
            self._coming = max(0, self._coming - 1)
        ending = False
        try:
            while True:
                with self._lock:
                    self._began.pop(me, None)
                    self._ends -= ending
                    ending = False
                    now = time.monotonic()
                    left_at = None
                    if (taken := self._next_job(now)) is not None:
                        job, in_a_place = taken
                        runs = job.take()
                        if in_a_place:
                            self._began[me] = now
                        else:
                            ending = True
                            self._ends += 1
                        # The system or Python's exit may refuse a thread, and those there are
                        # take the jobs that wait. This one still runs the job it took.
                        with contextlib.suppress(RuntimeError):
                            self._see_to_those_waiting(now)
                    elif self._may_take_a_place() and not self._watched:
                        self._watched = True
                        held = (b for b in self._began.values() if now - b < _LONG_S)
                        left_at = min(held) + _LONG_S
                    else:
                        self._there -= 1
                        # Many programs that computed at once left more threads than the jobs
                        # of now need. Each was started for a job that ran for long, so starting
                        # some again costs little beside it.
                        if len(self._came) > max(3 * self._places, 2 * self._there):
                            self._renew_threads()
                        return
                if left_at is not None:
                    time.sleep(max(0.0, left_at - now))
                    with self._lock:
                        self._watched = False
                    continue
                if runs:
                    job.run()
                # The next job may be long in coming, and this one holds what its call did.
                del job, taken
        except BaseException:
            # Another's code may raise in any thread it names, and this one ends then.
            with self._lock:
                self._there -= 1
                self._began.pop(me, None)
                self._ends -= ending
            raise


def run_at(
    loop: asyncio.AbstractEventLoop,
    pool: concurrent.futures.Executor,
    stage: Stage,
    fn: Callable[..., _T],
    *args: Any,
) -> asyncio.Future[_T]:
    """Run `fn` on `pool`, a job that is at `stage` of its call. An executor of the caller's own
    has its own order."""
    if isinstance(pool, _Workers):
        return asyncio.wrap_future(pool.submit_at(stage, fn, *args), loop=loop)
    return loop.run_in_executor(pool, fn, *args)


def hurry(pool: concurrent.futures.Executor | None, fn: Callable[..., Any]) -> None:
    """Let `fn`, a job of a stopped call, wait for no place on `pool`."""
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
