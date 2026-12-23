"""A caller's own code can end a call, by an exception that ends a program, or outlast its time.
`KeyboardInterrupt` and `SystemExit` in a tool, a gate, or a mount reach the caller. The time
limit ends a wait on an `async def` provider. A session's opening and closing tell of a mount
that failed, and each file a call leaves open is closed once, within a bounded wait."""

from __future__ import annotations

import asyncio
import textwrap
import time
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wasiverse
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
