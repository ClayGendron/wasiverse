"""A caller's own code can end a call, by an exception that ends a program, or outlast its time.
`KeyboardInterrupt` and `SystemExit` in a tool, a gate, or a mount reach the caller. The time
limit ends a wait on an `async def` provider. A session's opening and closing tell of a mount
that failed, and each file a call leaves open is closed once, within a bounded wait."""

from __future__ import annotations

import asyncio
import gc
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import warnings
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _drive
from wasiverse._inodes import _Inodes
from wasiverse._mounts import _MountDispatcher
from wasiverse._session import _CancelPass
from wasiverse.tools import tool

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._python_session_cases import LoggingSource
from tests.test_python_session_endings import (
    TWO_FILES_LEFT_OPEN,
    AsyncStagingHandles,
    StagingHandles,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

AT_EXIT = (
    "import atexit\n"
    "@atexit.register\n"
    "def last():\n"
    "    with open('/w/a.txt', 'w') as f: f.write('last words')\n"
)


def _mount(source: Any) -> list[wasiverse.Mount]:
    return [wasiverse.Mount(source, "/w", writable=True)]


def _ends_by(how: str, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Make the call blocking, or on an event loop with the entry of the same name."""
    if how == "blocking":
        return call(*args, **kwargs)
    owner = getattr(call, "__self__", wasiverse)
    return asyncio.run(getattr(owner, f"{call.__name__}_async")(*args, **kwargs))


@pytest.mark.parametrize("raised", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("where", ["tool", "gate"])
@pytest.mark.parametrize("how", ["blocking", "async"])
@pytest.mark.parametrize("kind", ["run", "session"])
def test_an_exception_that_ends_a_program_leaves_a_tool_or_a_gate_for_the_caller(
    artifacts_ready: Path, kind: str, how: str, where: str, raised: type[BaseException]
) -> None:
    """It is no failure for the program to see. The program is stopped, and the caller's call
    raises it."""

    def ends() -> bool:
        raise raised("from the caller's code")

    @tool
    def add(a: int, b: int) -> int:
        "Add two numbers."
        if where == "tool":
            ends()
        return a + b

    code = "from host import tools\ntry: print(tools.add(a=1, b=2))\nexcept BaseException: pass"
    options: dict[str, Any] = {
        "tools": [add],
        "gate": (lambda call: ends()) if where == "gate" else None,
    }
    if kind == "run":
        with pytest.raises(raised, match="from the caller's code"):
            _ends_by(how, wasiverse.run, "python", ["-c", code], **options)
        return
    s = wasiverse.open_session("python", **options)
    with pytest.raises(raised, match="from the caller's code"):
        _ends_by(how, s.run, code)
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "skipped")


@pytest.mark.parametrize("raised", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("when", ["at a close", "at a quit"])
def test_an_interrupt_in_a_mount_during_the_shutdown_reaches_the_caller(
    artifacts_ready: Path, when: str, raised: type[BaseException]
) -> None:
    """The program's exit handler writes to a mount, and the provider is interrupted there. The
    shutdown stops, the file it left open is closed with no commit, and the caller's own call
    raises the exception."""
    source = StagingHandles("")
    s = wasiverse.open_session("python", mounts=_mount(source))
    s.run(AT_EXIT)

    def write(handle: int, data: bytes, **_: Any) -> int:
        raise raised("in the provider")

    source.write = write  # type: ignore[method-assign,assignment]
    with pytest.raises(raised, match="in the provider"):
        s.close() if when == "at a close" else s.run("exit()")
    assert s.ended_reason is not None
    assert [e for e in source.log if e[0] == "close"] == [("close", "/a.txt", False)], source.log
    assert source.files == {"/a.txt": b""}
    s.close()


class BrokenWrites(LoggingSource):
    """A path provider whose write with bytes raises."""

    def write(self, path: str, data: bytes) -> None:
        if data:
            raise ValueError("the store is gone")
        super().write(path, data)


@pytest.mark.parametrize("by", ["close", "with"])
def test_a_close_warns_of_a_write_the_shutdown_lost(artifacts_ready: Path, by: str) -> None:
    """A close returns nothing, so a warning names the write its mount failed to take, from the
    line that closed the session."""
    s = wasiverse.open_session("python", mounts=_mount(BrokenWrites()))
    s.run(AT_EXIT)
    with pytest.warns(
        RuntimeWarning, match=r"close /w/a\.txt: write: ValueError: the store is gone"
    ) as seen:
        if by == "close":
            s.close()
        else:
            with s:
                pass
    assert [Path(w.filename).name for w in seen] == [Path(__file__).name]
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "finished")

    quiet = wasiverse.open_session("python", mounts=_mount(LoggingSource()))
    quiet.run(AT_EXIT)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        quiet.close()


def test_a_mount_that_fails_as_a_session_enters_its_folder_is_named(artifacts_ready: Path) -> None:
    """The program is told only of an I/O error. The caller is told what the provider raised."""

    class Broken(LoggingSource):
        def stat(self, path: str) -> Any:
            raise ValueError("the store is gone")

    told = r"cannot enter working directory /w/sub: I/O error \(.*ValueError: the store is gone\)"
    with pytest.raises(wasiverse.SessionEnded, match=told):
        wasiverse.open_session("python", mounts=_mount(Broken()), cwd="/w/sub").run("1")


def test_an_idle_end_lets_go_of_the_staged_bytes_with_no_call(artifacts_ready: Path) -> None:
    """The timer ends the session. No call finds it ended, and the bytes a path mount holds for
    its open file go all the same."""
    s = wasiverse.open_session("python", mounts=_mount(LoggingSource()), idle_timeout_s=0.5)
    s.run("f = open('/w/a.txt', 'wb', buffering=0); f.write(b'x' * 1000)")
    staging = s._dispatcher.staging  # type: ignore[attr-defined]
    assert staging.staged_bytes == 1000
    until = time.monotonic() + 30
    while staging.staged_bytes and time.monotonic() < until:
        time.sleep(0.05)
    assert staging.staged_bytes == 0
    assert s.ended_reason == "idle"


class NeverAnswers(AsyncStagingHandles):
    """An `async def` provider whose `at` waits far past any test's time, and notes that its wait
    was cancelled. With `every`, each such call waits, and else the first."""

    def __init__(self, at: str, *, every: bool = False) -> None:
        super().__init__("")
        self.at, self.every, self.waited = at, every, 0
        self.cancelled = 0

    async def _wait(self, method: str) -> None:
        if method == self.at and (self.every or not self.waited):
            self.waited += 1
            try:
                await asyncio.sleep(600)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise

    async def write(self, handle: int, data: bytes, **how: Any) -> int:  # type: ignore[override]
        await self._wait("write")
        return StagingHandles.write(self, handle, data, **how)

    async def close(self, handle: int, *, commit: bool = True) -> None:  # type: ignore[override]
        await self._wait("close")
        StagingHandles.close(self, handle, commit=commit)


@pytest.mark.parametrize("kind", ["run", "session"])
def test_the_time_limit_ends_a_wait_on_an_async_provider(artifacts_ready: Path, kind: str) -> None:
    """The provider's method is cancelled where it waits. The program is stopped as `timeout`,
    and its files are closed with no commit. It reads no answer of the call that ran out of
    time, or this one would go on from the error and end by itself."""
    code = "try:\n" + textwrap.indent(TWO_FILES_LEFT_OPEN, "  ") + "except OSError: pass\n"
    source = NeverAnswers("write")
    began = time.monotonic()
    if kind == "run":
        call = wasiverse.run_async("python", ["-c", code], mounts=_mount(source), timeout_s=2)
        out = asyncio.run(call)
    else:
        s = wasiverse.open_session("python", mounts=_mount(source))
        s.run("x = 1")
        out = asyncio.run(s.run_async(code, timeout_s=2))
        assert (s.ended_reason, s.shutdown_outcome) == ("timeout", "skipped"), (out, source.log)
    assert out.stopped == "timeout", out
    assert time.monotonic() - began < 20
    assert (source.waited, source.cancelled) == (1, 1)
    closes = [e for e in source.log if e[0] == "close"]
    assert closes == [("close", "/a.txt", False), ("close", "/b.txt", False)], source.log
    assert source.files == {"/a.txt": b"", "/b.txt": b""}


class SlowToClose(AsyncStagingHandles):
    """An `async def` provider whose close takes a while and then answers."""

    async def close(self, handle: int, *, commit: bool = True) -> None:  # type: ignore[override]
        await asyncio.sleep(0.3)
        StagingHandles.close(self, handle, commit=commit)


@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_second_cancel_cuts_no_close_short(artifacts_ready: Path, kind: str) -> None:
    """The caller's task is cancelled, and cancelled again while the files are closed. Each is
    still closed once, and the task ends cancelled after that."""
    source = SlowToClose("")
    code = TWO_FILES_LEFT_OPEN + "while True: pass"

    async def main() -> None:
        if kind == "run":
            call = wasiverse.run_async("python", ["-c", code], mounts=_mount(source))
        else:
            call = wasiverse.open_session("python", mounts=_mount(source)).run_async(code)
        task = asyncio.ensure_future(call)
        while len([e for e in source.log if e[0] == "write"]) < 2:
            await asyncio.sleep(0.05)
        for _ in range(8):
            task.cancel()
            await asyncio.sleep(0.05)
        with pytest.raises(asyncio.CancelledError):
            await task
        closes = [e for e in source.log if e[0] == "close"]
        assert closes == [("close", "/a.txt", False), ("close", "/b.txt", False)], source.log

    asyncio.run(main())


@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_provider_that_never_ends_its_close_holds_a_leave_only_so_long(
    artifacts_ready: Path, kind: str
) -> None:
    """A close that keeps nothing gets a second. Past it the provider is asked for nothing more,
    since its last call has not ended."""
    source = NeverAnswers("close", every=True)
    code = TWO_FILES_LEFT_OPEN + "while True: pass"

    async def main() -> float:
        if kind == "run":
            call = wasiverse.run_async("python", ["-c", code], mounts=_mount(source))
        else:
            call = wasiverse.open_session("python", mounts=_mount(source)).run_async(code)
        task = asyncio.ensure_future(call)
        while len([e for e in source.log if e[0] == "write"]) < 2:
            await asyncio.sleep(0.05)
        began = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - began

    assert 0.9 < asyncio.run(main()) < 10
    assert (source.waited, source.cancelled) == (1, 1)


SPIN = TWO_FILES_LEFT_OPEN + "while True: pass"
CLOSED_ONCE = [("close", "/a.txt", False), ("close", "/b.txt", False)]


def _closes(source: StagingHandles) -> list[tuple[str, str, object]]:
    return [e for e in source.log if e[0] == "close"]


class OfItsOwn(BaseException):
    """An exception that is no `Exception`, as `pytest.fail` raises in a test's own mount."""


@pytest.mark.parametrize("raised", [KeyboardInterrupt, SystemExit, OfItsOwn])
@pytest.mark.parametrize("provider", ["def", "async def"])
@pytest.mark.parametrize("how", ["blocking", "async"])
@pytest.mark.parametrize("kind", ["run", "session"])
def test_an_exception_that_ends_a_program_in_a_close_reaches_the_caller_and_every_file_is_closed(
    artifacts_ready: Path, kind: str, how: str, provider: str, raised: type[BaseException]
) -> None:
    """The time limit stops the program, and the provider raises as it is told to keep nothing.
    The caller gets the exception, and each file is still closed, once."""
    if (how, provider) == ("blocking", "async def"):
        pytest.skip("a blocking call takes no `async def` provider")

    asked: list[int] = []

    def close(handle: int, *, commit: bool = True) -> None:
        asked.append(handle)
        folder = source.staged.get(handle, ("/",))[0] == "/"
        StagingHandles.close(source, handle, commit=commit)
        if not folder:
            raise raised("from the close")

    async def close_async(handle: int, *, commit: bool = True) -> None:
        await asyncio.sleep(0)
        close(handle, commit=commit)

    if provider == "def":
        source = StagingHandles("")
        source.close = close  # type: ignore[method-assign]
    else:
        source = AsyncStagingHandles("")
        source.close = close_async  # type: ignore[method-assign,assignment]
    if kind == "run":
        call, args = wasiverse.run, ("python", ["-c", SPIN])
        options: dict[str, Any] = {"mounts": _mount(source)}
    else:
        call, args = wasiverse.open_session("python", mounts=_mount(source)).run, (SPIN,)  # type: ignore[assignment]
        options = {}
    with pytest.raises(raised, match="from the close"):
        _ends_by(how, call, *args, timeout_s=1, **options)
    assert _closes(source) == CLOSED_ONCE, source.log
    assert len(asked) == len(set(asked)), asked


class RaisesOnce(tuple[Any, ...]):
    """What an open returns, which raises as it is first looked at. A signal's handler can raise
    in wasiverse's own code at that point, with the file open and the program not told."""

    raises: BaseException | None

    def __len__(self) -> int:
        raised, self.raises = self.raises, None
        if raised is not None:
            raise raised
        return super().__len__()


@pytest.mark.parametrize("raised", [OfItsOwn, ValueError])
@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_file_opened_as_the_caller_leaves_is_closed(
    artifacts_ready: Path, kind: str, raised: type[BaseException]
) -> None:
    """The mount has given its handle, and an exception takes the place of the answer. The
    program never gets the file, so it is closed for it, once."""
    source = StagingHandles("")
    opens = source.open

    def first_raises(path: str, **flags: Any) -> tuple[int, wasiverse.Stat]:
        opened = RaisesOnce(opens(path, **flags))
        opened.raises = raised() if path == "/a.txt" else None
        return opened  # type: ignore[return-value]

    source.open = first_raises  # type: ignore[method-assign]
    code = "try:\n    open('/w/a.txt', 'w')\nexcept OSError as e: print(e.errno)"

    def call() -> Any:
        if kind == "run":
            return wasiverse.run("python", ["-c", code], mounts=_mount(source))
        with wasiverse.open_session("python", mounts=_mount(source)) as session:
            return session.run(code)

    if raised is OfItsOwn:
        with pytest.raises(OfItsOwn):
            call()
    else:
        # An ordinary exception in a mount is the mount's fault, wherever it came from.
        done = call()
        assert done.stdout.strip() == b"29", done
        assert [f.method for f in done.files.faults] == ["open"], done.files
    assert _closes(source) == CLOSED_ONCE[:1], source.log


@pytest.mark.parametrize(
    ("before", "raised"),
    [
        ("a close is found", OfItsOwn),
        ("a close is found", TimeoutError),
        ("the mount is asked", OfItsOwn),
        ("the run is given up", OfItsOwn),
    ],
)
def test_more_exceptions_as_a_caller_leaves_end_none_of_the_closes(
    artifacts_ready: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    raised: type[BaseException],
) -> None:
    """The caller leaves its run by an exception, and more signals come as the open files are
    closed. Each takes the place of a close the run asked for, which it asks for again."""
    source = StagingHandles("write")
    left = [3]
    owner, name = {
        "a close is found": (_drive, "_keeps_nothing"),
        "the mount is asked": (_Inodes, "closed"),
        "the run is given up": (_drive, "_give_up"),
    }[before]
    whole = getattr(owner, name)

    def raises_at_first(*args: Any) -> Any:
        if left[0] and not source.interrupt:
            left[0] -= 1
            raise raised
        return whole(*args)

    monkeypatch.setattr(owner, name, raises_at_first)
    with pytest.raises(KeyboardInterrupt):
        wasiverse.run("python", ["-c", TWO_FILES_LEFT_OPEN], mounts=_mount(source))
    assert left == [0]
    assert _closes(source) == CLOSED_ONCE, source.log


def _raises_once(
    whole: Callable[..., Any], raised: BaseException, *, once: Callable[[], object] = lambda: True
) -> Callable[..., Any]:
    """`whole`, but its first call after `once` is true raises, as a signal's handler can at a
    function's entry."""
    left = [raised]

    def first(*args: Any, **kwargs: Any) -> Any:
        if left and once():
            raise left.pop()
        return whole(*args, **kwargs)

    return first


@pytest.mark.parametrize("how", ["blocking", "async"])
@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_timeout_of_the_callers_own_that_lands_in_a_close_reaches_it_and_loses_no_file(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch, kind: str, how: str
) -> None:
    """A handler for `signal.alarm` raises `TimeoutError` before the mount was asked to close the
    file. That is no error of the mount's, so it comes out of the call as it was raised, and the
    file is closed, once."""
    alarm = TimeoutError("the alarm")
    source = StagingHandles("")
    # The file was written, so what comes is its close.
    closed = _raises_once(_Inodes.closed, alarm, once=lambda: source.log)
    monkeypatch.setattr(_Inodes, "closed", closed)
    code = "with open('/w/a.txt', 'w') as f: f.write('x')"
    if kind == "run":
        call, args = wasiverse.run, ("python", ["-c", code])
        options: dict[str, Any] = {"mounts": _mount(source)}
    else:
        call, args = wasiverse.open_session("python", mounts=_mount(source)).run, (code,)  # type: ignore[assignment]
        options = {}
    with pytest.raises(TimeoutError) as raised:
        _ends_by(how, call, *args, **options)
    assert raised.value is alarm
    assert _closes(source) == CLOSED_ONCE[:1], source.log


def test_a_timeout_of_the_callers_own_as_a_session_closes_loses_no_file(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handler raises as the session's shutdown hands a file over, before the mount was asked.
    The mount is asked again, so the file is kept."""
    source = StagingHandles("")
    session = wasiverse.open_session("python", mounts=_mount(source))
    session.run("f = open('/w/a.txt', 'w'); f.write('kept')")
    monkeypatch.setattr(_Inodes, "closed", _raises_once(_Inodes.closed, TimeoutError("the alarm")))
    session.close()
    assert _closes(source) == [("close", "/a.txt", True)], source.log
    assert source.files["/a.txt"] == b"kept"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGALRM")
def test_a_timeout_of_the_callers_own_inside_a_mounts_method_is_taken_for_the_mounts(
    artifacts_ready: Path,
) -> None:
    """Nothing tells the handler's exception from one the mount's code raised. The program gets
    an error for that one call and goes on, and each file is still closed once."""

    class Alarmed(StagingHandles):
        def write(self, handle: int, data: bytes, **how: Any) -> int:
            if not self.log:
                self.log.append(("alarm", "/a.txt", None))
                signal.raise_signal(signal.SIGALRM)
            return super().write(handle, data, **how)

    def on_alarm(*_: object) -> None:
        raise TimeoutError("the alarm")

    source = Alarmed("")
    code = (
        "import os\nf = os.open('/w/a.txt', os.O_WRONLY | os.O_CREAT)\n"
        "try: os.write(f, b'x')\nexcept TimeoutError: print('told')\nos.write(f, b'y')"
    )
    before = signal.signal(signal.SIGALRM, on_alarm)
    try:
        done = wasiverse.run("python", ["-c", code], mounts=_mount(source))
    finally:
        signal.signal(signal.SIGALRM, before)
    assert (done.exit_code, done.stdout) == (0, b"told\n"), done
    assert _closes(source) == [("close", "/a.txt", True)], source.log


@pytest.mark.parametrize(
    "where", ["the turn's end", "the leave", "the untold close", "the answer again"]
)
def test_a_second_signal_just_after_the_first_loses_no_file(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """A signal's handler can raise while the first one's exception is still being dealt with."""
    source = StagingHandles("" if where == "the untold close" else "write")
    closes = CLOSED_ONCE
    if where == "the turn's end":
        ended = _raises_once(wasiverse.Session._turn_ended, OfItsOwn())
        monkeypatch.setattr(wasiverse.Session, "_turn_ended", ended)
        session = wasiverse.open_session("python", mounts=_mount(source))
        with pytest.raises(OfItsOwn):
            session.run(TWO_FILES_LEFT_OPEN)
    elif where == "the leave":
        left = _raises_once(wasiverse.Session._door_abort, OfItsOwn())
        monkeypatch.setattr(wasiverse.Session, "_door_abort", left)
        session = wasiverse.open_session("python", mounts=_mount(source))
        with pytest.raises(OfItsOwn):
            session.run(TWO_FILES_LEFT_OPEN)
    elif where == "the untold close":
        opens, closes = source.open, CLOSED_ONCE[:1]

        def bad_stat(path: str, **flags: Any) -> Any:
            handle, stat = opens(path, **flags)
            return handle, stat if path == "/" else None

        source.open = bad_stat  # type: ignore[method-assign]
        closed = _raises_once(_Inodes.closed, OfItsOwn(), once=lambda: source.staged)
        monkeypatch.setattr(_Inodes, "closed", closed)
        with pytest.raises(OfItsOwn):
            wasiverse.run("python", ["-c", "open('/w/a.txt', 'w')"], mounts=_mount(source))
    else:
        asked: list[int] = []
        keeps, close = _drive._keeps_nothing, source.close

        def close_raises(handle: int, *, commit: bool = True) -> None:
            asked.append(handle)
            close(handle, commit=commit)
            if len(asked) == 1:
                raise OfItsOwn

        again = _raises_once(keeps, OfItsOwn(), once=lambda: asked)
        monkeypatch.setattr(_drive, "_keeps_nothing", again)
        source.close = close_raises  # type: ignore[method-assign]
        with pytest.raises(KeyboardInterrupt):
            wasiverse.run("python", ["-c", TWO_FILES_LEFT_OPEN], mounts=_mount(source))
        assert len(asked) == len(set(asked)), asked
    assert sorted(_closes(source)) == closes, source.log


@pytest.mark.parametrize("raised", [OfItsOwn, TimeoutError])
def test_a_signal_as_a_session_first_asks_for_a_close_loses_no_file(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch, raised: type[BaseException]
) -> None:
    """The caller left its turn, and the session closes the turn's files itself. The exception
    comes at the entry of what it asks, before the mount is reached, so it asks again."""
    source = StagingHandles("write")
    serves = _MountDispatcher.serve_beside_a_turn
    monkeypatch.setattr(
        _MountDispatcher, "serve_beside_a_turn", _raises_once(serves, raised("the signal"))
    )
    session = wasiverse.open_session("python", mounts=_mount(source))
    with pytest.raises(KeyboardInterrupt):
        session.run(TWO_FILES_LEFT_OPEN)
    assert sorted(_closes(source)) == CLOSED_ONCE, source.log


def test_a_signal_just_after_a_shutdowns_open_loses_no_file(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mount has opened a file for the session's exit handler, and the exception comes before
    the program is told, so the file is closed for it."""
    source = StagingHandles("")
    session = wasiverse.open_session("python", mounts=_mount(source))
    session.run(AT_EXIT)
    whole = _CancelPass.after_call

    def raises_after_the_open(self: Any) -> None:
        if source.staged and not source.log:
            source.log.append(("signal", "/a.txt", None))
            raise OfItsOwn
        whole(self)

    monkeypatch.setattr(_CancelPass, "after_call", raises_after_the_open)
    with pytest.raises(OfItsOwn):
        session.close()
    assert _closes(source) == CLOSED_ONCE[:1], source.log


def test_a_signal_as_a_call_ends_gives_ctrl_c_back(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blocking call on the main thread takes the process's Ctrl-C while it runs. It gives it
    back however it ends, so a later Ctrl-C stops the caller's own code."""
    begins = _drive._start_cancel_bridge

    def ends_by_raising(cancel: Any, run: Any) -> Callable[[], None]:
        return _raises_once(begins(cancel, run), OfItsOwn())

    monkeypatch.setattr(_drive, "_start_cancel_bridge", ends_by_raising)
    reader, writer = socket.socketpair()
    writer.setblocking(False)
    handler, fd = signal.getsignal(signal.SIGINT), writer.fileno()
    before = signal.set_wakeup_fd(fd)
    try:
        with pytest.raises(OfItsOwn):
            wasiverse.run("python", ["-c", "print(1)"])
        assert signal.getsignal(signal.SIGINT) is handler
        assert signal.set_wakeup_fd(before) == fd
    finally:
        signal.set_wakeup_fd(before)
        signal.signal(signal.SIGINT, handler)
        reader.close()
        writer.close()


SIGNALLED = """
import signal, sys, threading, time, wasiverse
from tests.test_python_session_endings import TWO_FILES_LEFT_OPEN, StagingHandles
def stop(*_): raise SystemExit(7)
signal.signal(signal.SIGTERM, stop)
code = TWO_FILES_LEFT_OPEN + "import time; time.sleep(0.6); os.write(a, b'more')\\nwhile True: pass"
class Source(StagingHandles):
    def write(self, *args, **how):
        done = super().write(*args, **how)
        if len(self.log) == 2:
            later = threading.Timer(0.3, signal.raise_signal, [signal.SIGTERM])
            later.start()
        return done
source = Source("")
mounts = [wasiverse.Mount(source, "/w", writable=True)]
try:
    if sys.argv[1] == "run":
        wasiverse.run("python", ["-c", code], mounts=mounts, timeout_s=20)
    else:
        wasiverse.open_session("python", mounts=mounts).run(code, timeout_s=20)
except SystemExit as e:
    print(e.code, [x for x in source.log if x[0] == "close"], source.log[2:3])
"""


@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_signal_handler_that_raises_as_the_program_asks_for_something_leaves_no_file_open(
    artifacts_ready: Path, kind: str
) -> None:
    """Python runs the handler of a signal that came while the program ran as the program next
    asks the caller for something. The exception takes the place of what was asked, and each
    file is closed all the same."""
    done = subprocess.run(
        [sys.executable, "-c", SIGNALLED, kind], capture_output=True, text=True, timeout=60
    )
    assert done.stdout.split("\n")[0] == f"7 {CLOSED_ONCE} {CLOSED_ONCE[:1]}", done


@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_cancel_as_a_stopped_calls_files_are_closed_makes_no_close_twice(
    artifacts_ready: Path, kind: str
) -> None:
    """The time limit stops the program, and the caller's task is cancelled in the first of the
    closes that follow. That close goes on to its end, and nothing runs on after the call."""

    class Counted(AsyncStagingHandles):
        now = most = 0

        async def close(self, handle: int, *, commit: bool = True) -> None:  # type: ignore[override]
            if self.staged.get(handle, ("/",))[0] == "/":
                return
            self.log.append(("begin", self.staged[handle][0], commit))
            self.now += 1
            self.most = max(self.most, self.now)
            try:
                await asyncio.sleep(0.4)
            finally:
                self.now -= 1
            StagingHandles.close(self, handle, commit=commit)

    source = Counted("")

    async def main() -> None:
        if kind == "run":
            call = wasiverse.run_async("python", ["-c", SPIN], mounts=_mount(source), timeout_s=1)
        else:
            s = wasiverse.open_session("python", mounts=_mount(source))
            call = s.run_async(SPIN, timeout_s=1)
        task = asyncio.ensure_future(call)
        while not source.now:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (source.now, source.most) == (0, 1), source.log

    asyncio.run(main())
    assert _closes(source) == CLOSED_ONCE, source.log
    assert len([e for e in source.log if e[0] == "begin"]) == 2, source.log


@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_commit_the_time_limit_cuts_short_is_followed_by_a_close_that_keeps_nothing(
    artifacts_ready: Path, kind: str
) -> None:
    """The provider's commit is cancelled where it waits, with its work half done. It is told to
    let the file go, as it is for every other file."""
    asked: list[tuple[str, bool]] = []

    class StuckCommit(AsyncStagingHandles):
        async def close(self, handle: int, *, commit: bool = True) -> None:  # type: ignore[override]
            path = self.staged.get(handle, ("/",))[0]
            if path != "/":
                asked.append((path, commit))
            if commit:
                await asyncio.sleep(600)
            StagingHandles.close(self, handle, commit=commit)

    source = StuckCommit("")
    code = TWO_FILES_LEFT_OPEN + "os._exit(0)"
    if kind == "run":
        call = wasiverse.run_async("python", ["-c", code], mounts=_mount(source), timeout_s=3)
        out = asyncio.run(call)
    else:
        s = wasiverse.open_session("python", mounts=_mount(source))
        out = asyncio.run(s.run_async(code, timeout_s=3))
    assert out.stopped == "timeout", out
    assert asked == [("/a.txt", True), ("/a.txt", False), ("/b.txt", False)]
    assert _closes(source) == CLOSED_ONCE, source.log


def test_only_an_end_no_call_made_lets_go_of_the_staged_bytes_on_a_thread_of_its_own(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close, and a turn that ends the session, let go of them on the caller's thread, and
    start no other."""
    started: list[str] = []
    end = wasiverse._mounts._MountDispatcher.end

    def noted(self: Any) -> None:
        started.append(threading.current_thread().name)
        end(self)

    monkeypatch.setattr(wasiverse._mounts._MountDispatcher, "end", noted)
    for last in (lambda s: s.close(), lambda s: s.run("exit()")):
        s = wasiverse.open_session("python", mounts=_mount(LoggingSource()))
        s.run("f = open('/w/a.txt', 'wb', buffering=0); f.write(b'x')")
        last(s)
        del s
    gc.collect()
    time.sleep(0.3)
    assert started and set(started) == {threading.current_thread().name}


@pytest.mark.parametrize("provider", ["def", "async def"])
@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_call_whose_executor_takes_no_more_work_closes_its_files(
    artifacts_ready: Path, kind: str, provider: str
) -> None:
    """The caller shuts its own executor down while a call steps on it, so the call can take no
    further step. It ends with Python's error for that, and each open file is still closed with
    no commit, once."""
    source = StagingHandles("") if provider == "def" else AsyncStagingHandles("")
    code = TWO_FILES_LEFT_OPEN + "print('open', flush=True)\nwhile True: pass"
    pool = ThreadPoolExecutor(1)
    options: dict[str, Any] = {"executor": pool, "on_output": lambda _: pool.shutdown(wait=False)}

    async def main() -> None:
        if kind == "run":
            await wasiverse.run_async("python", ["-c", code], mounts=_mount(source), **options)
        else:
            s = wasiverse.open_session("python", mounts=_mount(source))
            await s.run_async(code, **options)

    with pytest.raises(RuntimeError, match="cannot schedule new futures after shutdown"):
        asyncio.run(main())
    assert _closes(source) == CLOSED_ONCE, source.log


OUTLASTS_THE_EXITS_WAIT = """
import asyncio, sys, threading, time
import wasiverse
from wasiverse import _process
from tests.test_python_session_endings import TWO_FILES_LEFT_OPEN, AsyncStagingHandles

inside = threading.Event()
_process._EXIT_WAIT_S = 0.3


class Slow(AsyncStagingHandles):
    async def write(self, handle, data, **how):
        if self.staged[handle][0] == "/b.txt":
            inside.set()
            await asyncio.sleep(1.5)
        return await super().write(handle, data, **how)


source = Slow("")
mounts = [wasiverse.Mount(source, "/w", writable=True)]


async def main():
    if sys.argv[1] == "run":
        await wasiverse.run_async("python", ["-c", TWO_FILES_LEFT_OPEN], mounts=mounts)
    else:
        await wasiverse.open_session("python", mounts=mounts).run_async(TWO_FILES_LEFT_OPEN)


def work():
    try:
        asyncio.run(main())
    except RuntimeError as e:
        print("RuntimeError", e, flush=True)
    print([e for e in source.log if e[0] == "close"], flush=True)


threading.Thread(target=work, daemon=True).start()
inside.wait(60)
threading.Thread(target=time.sleep, args=(5,)).start()
"""


@pytest.mark.parametrize("kind", ["run", "session"])
def test_an_async_call_that_outlasts_the_wait_of_the_exit_closes_its_files(
    artifacts_ready: Path, kind: str
) -> None:
    """A daemon thread's call is in an `async def` mount as the main thread ends, and is there
    for longer than the exit waits, while another thread keeps Python alive. No executor takes
    its next step by then, so it raises Python's error, and closes its files first."""
    done = subprocess.run(
        [sys.executable, "-c", OUTLASTS_THE_EXITS_WAIT, kind], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    raised, closes = done.stdout.splitlines()
    assert raised.startswith("RuntimeError"), done.stdout
    assert closes == str(CLOSED_ONCE), done.stdout
