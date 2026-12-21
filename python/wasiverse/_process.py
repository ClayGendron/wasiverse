"""Single owner of Python-side process state, locks, wasiverse instances, executors, the
open sessions the exit hook closes, the in-flight calls stopped and drained as the process ends,
and fork hooks.

Documented lock acquisition order (never acquire out of order):
1. `_process.lock` (wasiverse map, executor, open session weakset, native-call counters)
2. Core locks inside `wasiverse._native` (`live_dirs -> cache -> ticker`)

Warning callbacks from `wasiverse-core` are dispatched after core releases all internal locks and
never acquire `_process.lock`.
"""

from __future__ import annotations

import atexit
import concurrent.futures
import contextlib
import os
import sys
import threading
import time
import warnings
import weakref
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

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
    _default_async_workers,
)

if TYPE_CHECKING:
    from wasiverse._session import Session


class _ShuttingDown(RuntimeError):
    """Raised when a native call is attempted after interpreter shutdown has begun."""


class _Process:
    """Process-wide singleton state container reset automatically after `os.fork()`."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._native_done = threading.Condition(self.lock)
        self._native_mod: Any = None
        self._front_doors: dict[
            tuple[str | None, str | None, bool, bool, str | None, bool], Any
        ] = {}
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        # The open sessions, which the exit hook closes; a session's life is wasiverse's.
        self._sessions: weakref.WeakSet[Session] = weakref.WeakSet()
        # The clock that the waits on a tool or a gate read, a seam a check may set.
        self.clock: Callable[[], float] = time.monotonic
        self._catalog: Any = None
        self._tool_threads_running: int = 0
        self._warning_installed: bool = False
        # The process that installed the warning bridge; only it clears the bridge at its exit.
        self._warning_pid: int | None = None
        # Every in-flight run or session turn on any thread, paired with its Python cancel hooks,
        # so the exit hook stops all of them before draining native frames.
        self._active_calls: dict[int, tuple[Any, tuple[Callable[[], None], ...]]] = {}
        self._next_call_id: int = 0
        # `_closing` is set first by the exit hook so no daemon thread starts a new native call.
        # `_final_closing` is set when `atexit` runs after non-daemon threads have ended.
        self._closing: bool = False
        self._final_closing: bool = False
        self._shutdown_tid: int | None = None
        # Active entries inside `wasiverse._native` (including callbacks with Rust below them on
        # the stack) and active compiles, which a cancel does not stop.
        self._in_native: int = 0
        self._in_native_by_thread: dict[int, int] = {}
        self._in_native_target_ids: dict[int, int] = {}
        self._closing_session_ids: dict[int, int] = {}
        self._orphaned_sessions: list[Any] = []
        self._in_compile: int = 0
        self._compile_tokens: dict[int, list[list[bool]]] = {}
        self._drain_timed_out: bool = False
        # Native handles dropped on other threads during shutdown stay referenced here until
        # `shutdown_all()` runs on the main thread, so their Rust destructors never run on a
        # daemon thread during finalization.
        self._deferred_drops: list[Any] = []
        # Compiles cannot be cancelled, so they wait up to `_compile_drain_timeout_s`.
        # Cancelled calls and callbacks beneath Rust wait up to `_drain_timeout_s`.
        self._drain_timeout_s: float = 10.0
        self._compile_drain_timeout_s: float = 600.0

    def defer_drop(self, obj: Any) -> None:
        """Keep `obj` alive until the main thread's exit cleanup so its destructor does not run
        on a daemon thread during shutdown."""
        with self.lock:
            self._deferred_drops.append(obj)

    def mark_orphaned_session(self, native: Any) -> None:
        """Record a native session whose turn holder has unwound during shutdown without calling
        `leave()`, so the exit drain can wake any thread waiting inside `Session.close()`."""
        with self._native_done:
            self._orphaned_sessions.append(native)
            self._native_done.notify_all()

    def _check_open_locked(
        self,
        *,
        allow_on_drain: bool = False,
        allow_closing: bool = False,
    ) -> None:
        if not self._closing and not sys.is_finalizing():
            return
        if (
            allow_closing
            and threading.get_ident() == self._shutdown_tid
            and not sys.is_finalizing()
        ):
            return
        if (
            allow_on_drain
            and not self._final_closing
            and not sys.is_finalizing()
            and not threading.current_thread().daemon
        ):
            return
        raise _ShuttingDown("wasiverse is shutting down")

    def check_open(self) -> None:
        """Raise `_ShuttingDown` once the exit hook has marked this process as closing."""
        with self.lock:
            self._check_open_locked()

    @contextlib.contextmanager
    def native_call(
        self,
        *,
        compiling: bool = False,
        allow_on_drain: bool = False,
        allow_closing: bool = False,
        target: Any = None,
        closing_session: Any = None,
    ) -> Iterator[None]:
        """Gate and count one entry into `wasiverse._native`.

        Checks the closing flag before yielding so no daemon thread enters native code during
        shutdown. Keeps the thread counted until the call returns, including while any callback
        runs with Rust frames below it on the stack.
        """
        tid = threading.get_ident()
        target_id = None if target is None else id(target)
        closing_id = None if closing_session is None else id(closing_session)
        compile_token: list[bool] | None = None
        with self.lock:
            self._check_open_locked(
                allow_on_drain=allow_on_drain,
                allow_closing=allow_closing,
            )
            self._in_native += 1
            self._in_native_by_thread[tid] = self._in_native_by_thread.get(tid, 0) + 1
            if target_id is not None:
                self._in_native_target_ids[target_id] = (
                    self._in_native_target_ids.get(target_id, 0) + 1
                )
            if closing_id is not None:
                self._closing_session_ids[closing_id] = (
                    self._closing_session_ids.get(closing_id, 0) + 1
                )
            if compiling:
                compile_token = [True]
                self._compile_tokens.setdefault(tid, []).append(compile_token)
                self._in_compile += 1
        try:
            yield
        finally:
            with self.lock:
                depth = self._in_native_by_thread.get(tid, 1) - 1
                if depth <= 0:
                    self._in_native_by_thread.pop(tid, None)
                else:
                    self._in_native_by_thread[tid] = depth
                self._in_native = max(0, self._in_native - 1)
                if target_id is not None:
                    t_depth = self._in_native_target_ids.get(target_id, 1) - 1
                    if t_depth <= 0:
                        self._in_native_target_ids.pop(target_id, None)
                    else:
                        self._in_native_target_ids[target_id] = t_depth
                if closing_id is not None:
                    c_depth = self._closing_session_ids.get(closing_id, 1) - 1
                    if c_depth <= 0:
                        self._closing_session_ids.pop(closing_id, None)
                    else:
                        self._closing_session_ids[closing_id] = c_depth
                if compile_token is not None:
                    tokens = self._compile_tokens.get(tid)
                    if tokens is not None:
                        try:
                            tokens.remove(compile_token)
                        except ValueError:
                            pass
                        if not tokens:
                            self._compile_tokens.pop(tid, None)
                    if compile_token[0]:
                        compile_token[0] = False
                        self._in_compile = max(0, self._in_compile - 1)
                if self._closing:
                    self._native_done.notify_all()

    def mark_compile_done(self) -> None:
        """Mark any compile active on this thread as finished while keeping it counted inside
        native code."""
        tid = threading.get_ident()
        with self.lock:
            tokens = self._compile_tokens.get(tid)
            if not tokens:
                return
            dropped = 0
            for token in tokens:
                if token[0]:
                    token[0] = False
                    dropped += 1
            if dropped:
                self._in_compile = max(0, self._in_compile - dropped)
                if self._closing:
                    self._native_done.notify_all()

    def load_native(self) -> Any:
        """Lazily import `wasiverse._native` and install the lock-free warning bridge once."""
        with self.lock:
            self._check_open_locked()
            if self._native_mod is not None:
                return self._native_mod
        from wasiverse import _native as native

        with self.lock:
            self._check_open_locked()
            if self._native_mod is None:
                self._native_mod = native
            mod = self._native_mod
            if not self._warning_installed:
                with self.native_call():
                    mod.native_set_warning_callback(_forward_core_warning)
                self._warning_installed = True
                self._warning_pid = os.getpid()
            if self._tool_threads_running > 0:
                with self.native_call():
                    mod.native_set_tool_threads_delta(self._tool_threads_running)
            return mod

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

    def get_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        """Return the process-owned worker pool of the async entries that are given no
        `executor=`: the CPU count's workers, at most 8, made at the first use."""
        with self.lock:
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=_default_async_workers(),
                    thread_name_prefix="wasiverse-worker",
                )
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
            self._check_open_locked()
            door = self._front_doors.get(key)
            if door is None:
                try:
                    with self.native_call():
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
        with self.native_call(target=native):
            reason: str | None = native.wait_ended(backstop_s)
        return reason

    def adjust_tool_threads(self, delta: int) -> int:
        with self.lock:
            if delta > 0:
                self._check_open_locked()
            native = self._native_mod
            if native is not None:
                with self.native_call():
                    count = int(native.native_set_tool_threads_delta(delta))
                self._tool_threads_running = max(0, self._tool_threads_running + delta)
                return count
            self._tool_threads_running = max(0, self._tool_threads_running + delta)
            return self._tool_threads_running

    @contextlib.contextmanager
    def active_call(
        self,
        run: Any,
        *on_cancel: Callable[[], None],
        allow_on_drain: bool = False,
    ) -> Iterator[None]:
        """Track an in-flight run or session turn on any thread so the exit hook cancels it."""
        with self.lock:
            self._check_open_locked(allow_on_drain=allow_on_drain)
            call_id = self._next_call_id
            self._next_call_id += 1
            self._active_calls[call_id] = (run, on_cancel)
            closing = self._closing
        try:
            if closing:
                try:
                    with self.native_call(allow_on_drain=allow_on_drain):
                        run.cancel()
                except Exception:
                    pass
                for cb in on_cancel:
                    try:
                        cb()
                    except Exception:
                        pass
            yield
        finally:
            with self.lock:
                self._active_calls.pop(call_id, None)

    def exiting(self) -> bool:
        """Whether the exit hook has started shutting down native calls."""
        with self.lock:
            return self._closing or sys.is_finalizing()

    def final_closing(self) -> bool:
        """Whether `atexit` shutdown has begun after non-daemon threads ended."""
        with self.lock:
            return self._final_closing or sys.is_finalizing()

    def _other_in_native(self, me: int) -> int:
        return self._in_native - self._in_native_by_thread.get(me, 0)

    def _other_in_compile(self, me: int) -> int:
        own = sum(1 for token in self._compile_tokens.get(me, ()) if token[0])
        return self._in_compile - own

    def _pop_closing_orphans_locked(self) -> list[Any]:
        if not self._orphaned_sessions or not self._closing_session_ids:
            return []
        ready: list[Any] = []
        keep: list[Any] = []
        for native in self._orphaned_sessions:
            if id(native) in self._closing_session_ids:
                ready.append(native)
            else:
                keep.append(native)
        self._orphaned_sessions = keep
        return ready

    def _drain_native_calls(self) -> bool:
        """Wait until no other thread is inside a native call, with finite bounds.

        A compile cannot be cancelled, so this waits up to `_compile_drain_timeout_s` while
        another thread is compiling. Once no compile is in flight, it waits up to
        `_drain_timeout_s` for cancelled calls and callbacks beneath Rust to return.
        """
        me = threading.get_ident()
        with self._native_done:
            if self._other_in_compile(me) > 0:
                if not self._native_done.wait_for(
                    lambda: self._other_in_compile(me) == 0,
                    timeout=self._compile_drain_timeout_s,
                ):
                    self._drain_timed_out = True
                    return False
            if self._other_in_native(me) == 0:
                return True
        # Only end a session turn whose owner has already unwound out of its drive loop
        # (`_orphaned_sessions`) and that has another thread waiting inside `Session.close()`.
        # That wakes `wait_ended()` without touching any session still in a mount callback or
        # draining on a non-daemon thread.
        while True:
            with self._native_done:
                if self._other_in_native(me) == 0:
                    return True
                ready = self._pop_closing_orphans_locked()
                if not ready:
                    woke = self._native_done.wait_for(
                        lambda: (
                            self._other_in_native(me) == 0
                            or any(
                                id(s) in self._closing_session_ids for s in self._orphaned_sessions
                            )
                        ),
                        timeout=self._drain_timeout_s,
                    )
                    if self._other_in_native(me) == 0:
                        return True
                    if not woke:
                        self._drain_timed_out = True
                        return False
                    ready = self._pop_closing_orphans_locked()
            for native in ready:
                try:
                    with self.native_call(allow_closing=True):
                        native.leave()
                except Exception:
                    pass

    def _cancel_active_calls(self) -> None:
        with self.lock:
            entries = list(self._active_calls.values())
        for run, callbacks in entries:
            try:
                with self.native_call(allow_closing=True):
                    run.cancel()
            except Exception:
                pass
            for cb in callbacks:
                try:
                    cb()
                except Exception:
                    pass

    def begin_exit(self, *, final: bool = False) -> bool:
        """Set the closing flag first, cancel every in-flight call on every thread, and wait until
        no other thread holds a native frame."""
        me = threading.get_ident()
        with self.lock:
            self._closing = True
            if final:
                self._final_closing = True
            prev_tid = self._shutdown_tid
            self._shutdown_tid = me
        try:
            self._cancel_active_calls()
            return self._drain_native_calls()
        finally:
            with self.lock:
                self._shutdown_tid = prev_tid

    def stop_stepping_runs(self) -> None:
        """Stop every in-flight call as the main thread ends and wait for native calls to drain.

        Setting the closing flag first stops daemon threads from starting new native calls during
        shutdown. Waiting for active native calls leaves no Rust frame on any thread before
        Python begins finalization.
        """
        self.begin_exit(final=False)

    def _release_deferred_drops(self, skip_ids: set[int]) -> None:
        with self.lock:
            deferred = list(self._deferred_drops)
            self._deferred_drops.clear()
        kept: list[Any] = []
        for obj in deferred:
            if id(obj) in skip_ids:
                kept.append(obj)
                continue
            try:
                if hasattr(obj, "abandon"):
                    with self.native_call(allow_closing=True):
                        obj.abandon()
                    if hasattr(obj, "ended") and hasattr(obj, "leave"):
                        with self.native_call(allow_closing=True):
                            ended = obj.ended()
                        if ended is None:
                            with self.native_call(allow_closing=True):
                                obj.leave()
                elif hasattr(obj, "close"):
                    with self.native_call(allow_closing=True):
                        obj.close()
            except Exception:
                pass
        if kept:
            with self.lock:
                self._deferred_drops.extend(kept)

    def shutdown_all(self) -> None:
        """Final `atexit` hook, and the fallback when `threading._register_atexit` is absent.

        Sets the closing flag first, cancels and drains remaining native calls without repeating
        an expired wait, closes open sessions, shuts down the executor, and clears the warning
        bridge.
        """
        me = threading.get_ident()
        with self.lock:
            self._closing = True
            self._final_closing = True
            prev_tid = self._shutdown_tid
            self._shutdown_tid = me
        try:
            self._cancel_active_calls()
            with self.lock:
                already_clear = self._other_in_native(me) == 0
                already_timed_out = self._drain_timed_out
            if already_clear:
                drained = True
            elif already_timed_out:
                drained = False
            else:
                drained = self._drain_native_calls()
            with self.lock:
                in_native_ids = set() if drained else set(self._in_native_target_ids)
                active_ids = {id(run) for run, _ in self._active_calls.values()}
                skip_leave_ids = in_native_ids | active_ids
                orphans = list(self._orphaned_sessions)
                self._orphaned_sessions.clear()
                sessions = list(self._sessions)
                self._sessions.clear()
                executors = [] if self._executor is None else [self._executor]
                self._executor = None
                native = self._native_mod if self._warning_pid == os.getpid() else None
            for s in sessions:
                s_native = s._native
                if s_native is None:
                    continue
                if id(s_native) in in_native_ids:
                    self.defer_drop(s_native)
                    continue
                try:
                    s._close_at_exit(allow_leave=id(s_native) not in active_ids)
                except Exception:
                    pass
            for orphan in orphans:
                if id(orphan) in skip_leave_ids:
                    self.defer_drop(orphan)
                    continue
                try:
                    with self.native_call(allow_closing=True):
                        ended = orphan.ended()
                    if ended is None:
                        with self.native_call(allow_closing=True):
                            orphan.leave()
                except Exception:
                    pass
            self._release_deferred_drops(skip_leave_ids)
            for ex in executors:
                try:
                    ex.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass
            if native is not None:
                try:
                    with self.native_call(allow_closing=True):
                        native.native_set_warning_callback(None)
                except Exception:
                    pass
        finally:
            with self.lock:
                self._shutdown_tid = prev_tid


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
    if (
        _STATE._native_mod is None
        or not isinstance(exc, Exception)
        or isinstance(exc, _ShuttingDown)
        or sys.is_finalizing()
    ):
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
    _STATE._native_mod = parent._native_mod
    _STATE._warning_installed = parent._warning_installed
    _STATE._warning_pid = parent._warning_pid


def _stop_stepping_runs() -> None:
    _STATE.stop_stepping_runs()


def _install_process_hooks() -> None:
    atexit.register(lambda: _STATE.shutdown_all())
    # Python joins the executors' workers as the main thread ends, before atexit's handlers run,
    # from a hook the executors' module adds when it is imported. Hooks added there run last
    # first, so the calls are stopped and drained before that join. Where that hook is missing or
    # cannot be added (a first import during atexit), `shutdown_all` in `atexit` acts as the
    # fallback.
    register_before_join = getattr(threading, "_register_atexit", None)
    if callable(register_before_join):
        try:
            import concurrent.futures.thread  # noqa: F401

            register_before_join(_stop_stepping_runs)
        except RuntimeError:
            pass
    register_at_fork = getattr(os, "register_at_fork", None)
    if callable(register_at_fork):
        register_at_fork(after_in_child=_reset_after_fork)


_install_process_hooks()
