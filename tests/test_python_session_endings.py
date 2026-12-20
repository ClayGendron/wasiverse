"""How a Python session ends: a close runs the program's shutdown and the files it leaves
open reach the host, a shutdown that never ends is stopped, a session whose turn was stopped
skips it, and what a session holds across turns (files, folders, limits) holds to its end."""

from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests._fixtures import REPO_ROOT, _wasiverse_test_env, artifacts_ready
from tests._python_session_cases import (
    CALLING_HANDLER,
    LOOP,
    SEEN_HOST,
    SEEN_TOOL,
    CallerCalls,
    LoggingSource,
    blocking_tool,
    handler_writing,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

BUFFERED = "f = open('{path}', 'w'); f.write('x' * 100)\ndef g(): pass"


def test_a_close_runs_the_programs_shutdown(artifacts_ready: Path, tmp_path: Path) -> None:
    """A close runs the exit handlers and writes out a file left open, still in Python's own
    buffer, beside a function the program defined; with no time for a shutdown it is skipped,
    and neither happens."""
    with wasiverse.open_session(
        "python", grants=[wasiverse.Grant(tmp_path, "/w", writable=True)], shutdown_timeout_s=60
    ) as s:
        assert s.run(handler_writing("/w/atexit.txt")).exit_code == 0
        assert s.run(BUFFERED.format(path="/w/buffered.txt")).exit_code == 0
        assert (tmp_path / "buffered.txt").stat().st_size == 0
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "finished")
    assert (tmp_path / "atexit.txt").read_text() == "ran"
    assert (tmp_path / "buffered.txt").stat().st_size == 100

    source = LoggingSource()
    with wasiverse.open_session(
        "python", mounts=[wasiverse.Mount(source, "/m", writable=True)], shutdown_timeout_s=60
    ) as s:
        assert s.run(BUFFERED.format(path="/m/buffered.txt")).exit_code == 0
        assert b"x" * 100 not in source.writes("/buffered.txt")
    assert source.writes("/buffered.txt")[-1] == b"x" * 100, source.log

    skip = tmp_path / "skip"
    skip.mkdir()
    with wasiverse.open_session(
        "python", grants=[wasiverse.Grant(skip, "/w", writable=True)], shutdown_timeout_s=0
    ) as s:
        s.run(handler_writing("/w/atexit.txt"))
        s.run(BUFFERED.format(path="/w/buffered.txt"))
    assert s.shutdown_outcome == "skipped"
    assert not (skip / "atexit.txt").exists()
    assert (skip / "buffered.txt").stat().st_size == 0


def test_a_close_ends_the_session_once(artifacts_ready: Path) -> None:
    """A second close changes nothing, a turn after a close is told the session closed, a
    session that never ran a turn closes too, and leaving a `with` block on an exception
    closes the session."""
    before = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("python", root=True, shutdown_timeout_s=60)
    assert wasiverse.stats()["sessions_open"] == before + 1
    assert s.run("pass").exit_code == 0
    s.close()
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "finished")
    assert wasiverse.stats()["sessions_open"] == before
    s.close()
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "finished")
    with pytest.raises(wasiverse.SessionEnded) as e:
        s.run("pass")
    assert e.value.reason == "closed"
    never = wasiverse.open_session("python")
    never.close()
    assert never.ended_reason == "closed"
    with pytest.raises(ZeroDivisionError):
        with wasiverse.open_session("python") as w:
            raise ZeroDivisionError
    assert w.ended_reason == "closed"


HOG = "import atexit\natexit.register(lambda: [0 for _ in iter(int, 1)])\n"
BURN = "def burn():\n    t = 0\n    for i in range(N):\n        t += i\n"


def _closes(s: wasiverse.Session, want: str, before: int) -> None:
    s.close()
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", want)
    assert wasiverse.stats()["sessions_open"] == before


def test_a_shutdown_is_bounded_by_the_sessions_fuel(artifacts_ready: Path) -> None:
    """With a fuel limit, an exit handler that never ends is stopped by it, one that fits the
    limit runs to its end, and one past it is stopped; the time bound is far off, so only the
    fuel can stop them, and the session closes in every case."""
    before = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("python", max_fuel=10**9, shutdown_timeout_s=600)
    s.run(HOG)
    _closes(s, "stopped", before)
    with wasiverse.open_session("python", max_fuel=10**11) as probe:
        probe.run(BURN.replace("N", "100_000"))
        per = (probe.run("burn()").fuel_used or 0) / 100_000
    handler = BURN.replace("N", str(int(10**9 / per))) + "import atexit\natexit.register(burn)\n"
    s = wasiverse.open_session("python", max_fuel=4 * 10**9, shutdown_timeout_s=600)
    assert s.run(handler).exit_code == 0
    _closes(s, "finished", before)
    s = wasiverse.open_session("python", max_fuel=10**9, shutdown_timeout_s=600)
    assert s.run(handler).exit_code == 0
    _closes(s, "stopped", before)


def test_a_shutdown_is_bounded_by_its_time(artifacts_ready: Path) -> None:
    """Without a fuel limit, an exit handler that computes past the shutdown's time is stopped
    there, and the session closes."""
    before = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("python", shutdown_timeout_s=0.5)
    s.run("import atexit\ndef spin():\n    while True:\n        pass\natexit.register(spin)\n")
    _closes(s, "stopped", before)


def test_a_sleep_in_a_shutdown_waits_or_is_stopped(artifacts_ready: Path, tmp_path: Path) -> None:
    """A sleep in an exit handler is a real wait: one longer than the shutdown's time is
    stopped there, and does not return early for the handlers after it to run."""
    s = wasiverse.open_session(
        "python", grants=[wasiverse.Grant(tmp_path, "/w", writable=True)], shutdown_timeout_s=0.5
    )
    s.run(
        "import atexit, time\n"
        "def after():\n    open('/w/after.txt', 'w').write(repr(time.monotonic() - t0))\n"
        "atexit.register(after)\n"
        "def nap():\n    global t0\n    t0 = time.monotonic()\n    time.sleep(10**6)\n"
        "atexit.register(nap)\n"
    )
    s.close()
    assert not (tmp_path / "after.txt").exists(), (tmp_path / "after.txt").read_text()
    assert s.shutdown_outcome == "stopped"


def test_an_exit_handler_that_exits_ends_the_shutdown_there(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A handler that raises `SystemExit` lets the shutdown finish; handlers run last registered
    first, so an `os._exit` registered last ends the shutdown before the handler that writes."""
    before = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("python", shutdown_timeout_s=60)
    s.run(
        "import atexit, sys\ndef h():\n    atexit.register(print, 'b')\n    sys.exit(7)\n"
        "atexit.register(h)\n"
    )
    _closes(s, "finished", before)
    s = wasiverse.open_session(
        "python", grants=[wasiverse.Grant(tmp_path, "/w", writable=True)], shutdown_timeout_s=60
    )
    s.run(handler_writing("/w/h.txt") + "import os\natexit.register(os._exit, 5)\n")
    s.close()
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "finished")
    assert wasiverse.stats()["sessions_open"] == before
    assert not (tmp_path / "h.txt").exists()


def test_a_stopped_shutdown_calls_the_caller_no_more(artifacts_ready: Path) -> None:
    """Once a shutdown is stopped, the program is gone: none of its host calls or tool calls
    reaches the caller while another session runs."""
    count = [0]

    def host(frame: bytes) -> bytes:
        count[0] += 1
        return b""

    s = wasiverse.open_session("python", on_host_call=host, shutdown_timeout_s=0.5)
    s.run(
        "import atexit, _host\ndef again():\n    while True:\n        try:\n"
        "            _host.call(b'x')\n        except OSError:\n            pass\n"
        "atexit.register(again)\n"
    )
    s.close()
    assert s.shutdown_outcome == "stopped"
    seen = count[0]
    with wasiverse.open_session("python") as other:
        other.run("print(1)")
    assert count[0] == seen

    calls = [0]

    def ping() -> str:
        """Count."""
        calls[0] += 1
        return "p"

    s = wasiverse.open_session("python", tools=[ping], shutdown_timeout_s=0.5)
    s.run(
        "import atexit\nfrom host import tools\n"
        "def again():\n    while True:\n        try:\n            tools.ping()\n"
        "        except Exception:\n            pass\n"
        "atexit.register(again)\n"
    )
    s.close()
    assert s.shutdown_outcome == "stopped"
    seen = calls[0]
    with wasiverse.open_session("python") as other:
        other.run("print(1)")
    assert calls[0] == seen


def _closing(tmp_path: Path, caller: CallerCalls, *, tools: bool) -> wasiverse.Session:
    """A session with the caller's host function, or with its tool and gate, whose program has
    an exit handler that calls both."""
    grant = wasiverse.Grant(tmp_path, "/w", writable=True)
    if tools:
        s = wasiverse.open_session(
            "python", grants=[grant], tools=[caller.ping], gate=caller.gate, shutdown_timeout_s=60
        )
    else:
        s = wasiverse.open_session(
            "python", grants=[grant], on_host_call=caller.host, shutdown_timeout_s=60
        )
    assert s.run(CALLING_HANDLER).exit_code == 0
    return s


@pytest.mark.parametrize("ending", ["close", "with", "garbage collection"])
@pytest.mark.parametrize("tools", [False, True], ids=["host", "tools"])
def test_a_close_calls_nothing_of_the_callers_and_the_program_is_told(
    artifacts_ready: Path, tmp_path: Path, ending: str, tools: bool
) -> None:
    """A close runs the exit handlers, but no host function, tool, or gate of the caller's: a
    close may come at a time and on a thread the caller did not pick. A host call fails with
    `OSError`, and a tool call raises `ToolDenied`, which the handler can catch."""
    caller = CallerCalls()
    s = _closing(tmp_path, caller, tools=tools)
    if ending == "close":
        s.close()
    elif ending == "with":
        with s:
            pass
    else:
        del s
        gc.collect()
    assert caller.calls == []
    seen = (tmp_path / "seen.txt").read_text().splitlines()
    assert seen[1 if tools else 0] == (SEEN_TOOL if tools else SEEN_HOST), seen


def test_a_tool_call_refused_at_a_close_leaves_the_other_exit_handlers_to_run(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """An exit handler whose tool call is refused and not caught stops there, and the program's
    other exit handlers still run."""
    caller = CallerCalls()
    with wasiverse.open_session(
        "python",
        grants=[wasiverse.Grant(tmp_path, "/w", writable=True)],
        tools=[caller.ping],
        shutdown_timeout_s=60,
    ) as s:
        s.run(handler_writing("/w/after.txt"))
        s.run("import atexit\nfrom host import tools\natexit.register(tools.ping)\n")
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "finished")
    assert caller.calls == []
    assert (tmp_path / "after.txt").read_text() == "ran"


@pytest.mark.parametrize("case", ["exit", "fuel", "close during a turn"])
def test_no_shutdown_runs_after_a_stopped_turn_or_an_exit(
    artifacts_ready: Path, tmp_path: Path, case: str
) -> None:
    """A session whose program exited, or whose turn was stopped, has no program left to shut
    down: its exit handlers never run."""
    grants = [wasiverse.Grant(tmp_path, "/w", writable=True)]
    started, release = threading.Event(), threading.Event()
    if case == "exit":
        s = wasiverse.open_session("python", grants=grants, shutdown_timeout_s=60)
        s.run(handler_writing("/w/h.txt"))
        s.run("import os; os._exit(4)")
    elif case == "fuel":
        s = wasiverse.open_session("python", grants=grants, shutdown_timeout_s=60, max_fuel=10**9)
        s.run(handler_writing("/w/h.txt"))
        s.run(LOOP)
    else:
        s = wasiverse.open_session(
            "python", grants=grants, shutdown_timeout_s=60, tools=[blocking_tool(started, release)]
        )
        s.run(handler_writing("/w/h.txt"))

        def turn() -> None:
            try:
                s.run("from host import tools\ntools.block()")
            except wasiverse.SessionEnded:
                pass

        t = threading.Thread(target=turn)
        t.start()
        assert started.wait(60)
        s.close()
        release.set()
        t.join(60)
    s.close()
    assert (s.shutdown_outcome, (tmp_path / "h.txt").exists()) == ("skipped", False), case


def test_a_close_from_the_turns_own_host_call_ends_the_session(artifacts_ready: Path) -> None:
    """A close made inside the caller's answer to a host call, on the turn's own thread, ends
    the session `closed` there: the turn does not run on, and comes back stopped or told the
    session ended."""
    holder: dict[str, wasiverse.Session] = {}

    def host(frame: bytes) -> bytes:
        holder["s"].close()
        return b""

    s = wasiverse.open_session("python", on_host_call=host)
    holder["s"] = s
    try:
        r = s.run("import _host\n_host.call(b'x')\n" + LOOP, max_fuel=10**11)
        assert r.stopped == "cancelled", r
    except wasiverse.SessionEnded as e:
        assert e.reason == "closed"
    assert s.ended_reason == "closed"


def test_a_turn_asked_for_inside_a_host_call_fails_that_call(artifacts_ready: Path) -> None:
    """The caller's answer to a host call that asks the same session for a turn is refused as
    busy; the program sees its host call fail, and the turn and the session go on."""
    holder: dict[str, wasiverse.Session] = {}
    caught: list[BaseException] = []

    def host(frame: bytes) -> bytes:
        try:
            holder["h"].run("1")
        except BaseException as e:
            caught.append(e)
            raise
        return b"no"

    with wasiverse.open_session("python", on_host_call=host) as h:
        holder["h"] = h
        code = "import _host\ntry:\n    _host.call(b'x')\nexcept OSError:\n    print('fault')\n"
        r = h.run(code)
        assert (r.exit_code, r.stdout) == (0, b"fault\n"), r
        assert [type(e) for e in caught] == [wasiverse.SessionBusy]
        assert h.run("print(2)").stdout == b"2\n"


def test_two_sessions_on_two_threads_share_nothing(artifacts_ready: Path) -> None:
    before = wasiverse.stats()["sessions_open"]
    a = wasiverse.open_session("python", root=True)
    b = wasiverse.open_session("python", root=True)
    assert wasiverse.stats()["sessions_open"] == before + 2
    outs: list[bytes] = []

    def turns(s: wasiverse.Session, x: int) -> None:
        s.run(f"x = {x}\n_ = open('/mine.txt', 'w').write('{x}')")
        outs.append(s.run("print(x, open('/mine.txt').read())").stdout)

    ta = threading.Thread(target=turns, args=(a, 1))
    tb = threading.Thread(target=turns, args=(b, 2))
    ta.start(), tb.start()
    ta.join(120), tb.join(120)
    assert sorted(outs) == [b"1 1\n", b"2 2\n"], outs
    a.close(), b.close()
    assert wasiverse.stats()["sessions_open"] == before


def test_files_and_limits_carry_across_turns(artifacts_ready: Path, tmp_path: Path) -> None:
    """A file a turn opened on a mount stays open for the next turn to write, a grant's file is
    on the host when the turn returns, and the file call limit counts across turns: the turn
    that passes it ends the session."""
    source = LoggingSource()
    with wasiverse.open_session(
        "python", mounts=[wasiverse.Mount(source, "/m", writable=True)]
    ) as s:
        r = s.run(
            "import os\nfd = os.open('/m/out.txt', os.O_WRONLY | os.O_CREAT)\nos.write(fd, b'a')"
        )
        assert r.exit_code == 0, r
        r = s.run("os.write(fd, b'b')\nos.close(fd)")
        assert r.exit_code == 0, r
        assert source.files["/out.txt"] == b"ab", source.log
    with wasiverse.open_session(
        "python", grants=[wasiverse.Grant(tmp_path, "/w", writable=True)]
    ) as s:
        assert s.run("open('/w/one.txt', 'w').write('1')").exit_code == 0
        assert (tmp_path / "one.txt").read_text() == "1"
    s = wasiverse.open_session(
        "python", mounts=[wasiverse.Mount(LoggingSource(), "/m", writable=True)], max_file_calls=3
    )
    r = s.run("import os\nfor i in range(10):\n    os.path.exists(f'/m/{i}')\n")
    assert (r.stopped, s.ended_reason) == ("out of file calls", "out of file calls"), r
    s.close()


def test_the_cap_on_open_files_counts_across_turns_and_the_shutdown(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A session's cap on open files counts the files every turn left open: a later turn may
    open none until one is closed, and a shutdown that tries to pass the cap finishes."""
    with wasiverse.open_session(
        "python",
        grants=[wasiverse.Grant(tmp_path, "/w", writable=True)],
        max_open_files=8,
        shutdown_timeout_s=60,
    ) as s:
        first = s.run(
            "import errno\nkept = []\n"
            "try:\n    while True:\n        kept.append(open(f'/w/{len(kept)}.txt', 'w'))\n"
            "except OSError as e:\n    print(len(kept), e.errno == errno.EMFILE)\n"
        )
        count, emfile = first.stdout.split()
        assert emfile == b"True" and 0 < int(count) <= 8, first
        second = s.run(
            "try:\n    open('/w/more.txt', 'w')\n    print('opened')\n"
            "except OSError as e:\n    print(e.errno == errno.EMFILE)\n"
        )
        assert second.stdout == b"True\n", second
        third = s.run("kept.pop().close()\nkept.append(open('/w/again.txt', 'w'))\nprint('ok')")
        assert third.stdout == b"ok\n", third
        s.run(
            "import atexit\n"
            "def fill():\n    try:\n        while True:\n"
            "            kept.append(open('/w/x', 'w'))\n"
            "    except OSError:\n        pass\n"
            "atexit.register(fill)\n"
        )
        assert s.ended_reason is None
    assert s.shutdown_outcome == "finished"


def test_a_sessions_import_path_and_its_refusal(artifacts_ready: Path, tmp_path: Path) -> None:
    """A module imported from the session's import path raises with the turn named in its
    traceback; the path is last on `sys.path`; and a writable folder inside the import path
    is refused before the session opens."""
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "mylib.py").write_text("def boom():\n    raise ValueError('boom')\n")
    with wasiverse.open_session(
        "python", grants=[wasiverse.Grant(lib, "/lib")], import_path=["/lib"]
    ) as s:
        r = s.run("import sys, mylib\nmylib.boom()")
        assert r.exit_code == 1 and b'File "<turn 1>", line 2' in r.stderr, r.stderr
        assert r.stdout == b""
        assert s.run("print(sys.path[-1])").stdout == b"/lib\n"
    w = lib / "w"
    w.mkdir()
    before = wasiverse.stats()["sessions_open"]
    with pytest.raises(ValueError, match="writable"):
        wasiverse.open_session(
            "python",
            grants=[wasiverse.Grant(lib, "/lib"), wasiverse.Grant(w, "/lib/w", writable=True)],
            import_path=["/lib"],
        )
    assert wasiverse.stats()["sessions_open"] == before


def test_a_turn_cancelled_before_its_worker_starts_leaves_the_session_open(
    artifacts_ready: Path,
) -> None:
    """An async turn cancelled while it waits for a worker of a busy executor never started:
    the session is not ended, and its next turn runs."""

    async def main() -> None:
        pool = concurrent.futures.ThreadPoolExecutor(1)
        busy = threading.Event()
        blocker = pool.submit(busy.wait, 60)
        try:
            with wasiverse.open_session("python") as q:
                queued = asyncio.ensure_future(q.run_async("print(5)", executor=pool))
                await asyncio.sleep(0)
                queued.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await queued
                busy.set()
                blocker.result(60)
                assert q.ended_reason is None
                assert (await q.run_async("print(6)", executor=pool)).stdout == b"6\n"
        finally:
            busy.set()
            pool.shutdown()

    asyncio.run(main())


def _child(script: str, *args: str) -> list[str]:
    done = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=300,
        cwd=REPO_ROOT,
        env={**os.environ},
    )
    assert done.returncode == 0, (done.returncode, done.stderr[-1500:])
    return done.stdout.splitlines()


FORK = r"""
import os
import signal
import wasiverse
s = wasiverse.open_session("python", root=True)
s.run("open('/kept.txt', 'w').write('k')")
pid = os.fork()
if pid == 0:
    try:
        s.run("pass")
        print("child ran", flush=True)
    except RuntimeError:
        print("child refused", flush=True)
    s.close()
    os._exit(0)
os.waitpid(pid, 0)
print(s.run("print(open('/kept.txt').read())").stdout.decode().strip())
s.close()
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is not available on this system")
def test_a_forked_child_leaves_the_parents_session_whole(artifacts_ready: Path) -> None:
    """The child of a fork is refused a turn of its parent's session, and its close does not
    end the session for the parent, which runs on with its files."""
    assert _child(FORK) == ["child refused", "k"]


AT_EXIT = r"""
import sys
import wasiverse
grant = sys.argv[1]
s = wasiverse.open_session(
    "python",
    shutdown_timeout_s=60,
    grants=[wasiverse.Grant(grant, "/g", writable=True)],
)
s.run(HANDLER)
print("exiting")
"""


def test_a_session_left_open_at_process_exit_runs_its_shutdown(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A process that ends with a session still open runs the program's shutdown first, so its
    exit handlers write what they hold."""
    script = AT_EXIT.replace("HANDLER", repr(handler_writing("/g/handler.txt")))
    assert _child(script, str(tmp_path)) == ["exiting"]
    assert (tmp_path / "handler.txt").read_text() == "ran"


AT_EXIT_CALLING = r"""
import sys
import wasiverse
from tests._python_session_cases import CALLING_HANDLER, CallerCalls

folder, log, tools = sys.argv[1], sys.argv[2], sys.argv[3] == "tools"


class Logged(CallerCalls):
    "The caller's functions, each writing its call to a file the parent reads."

    def __init__(self):
        super().__init__()
        self.calls = Log()


class Log(list):
    def append(self, name):
        with open(log, "a") as f:
            f.write(name + "\n")


caller = Logged()
grant = [wasiverse.Grant(folder, "/w", writable=True)]
if tools:
    s = wasiverse.open_session(
        "python", grants=grant, tools=[caller.ping], gate=caller.gate, shutdown_timeout_s=60
    )
else:
    s = wasiverse.open_session(
        "python", grants=grant, on_host_call=caller.host, shutdown_timeout_s=60
    )
s.run(CALLING_HANDLER)
print("exiting")
"""


@pytest.mark.parametrize("tools", [False, True], ids=["host", "tools"])
def test_a_close_at_process_exit_calls_nothing_of_the_callers(
    artifacts_ready: Path, tmp_path: Path, tools: bool
) -> None:
    """A session left open when the process exits runs its exit handlers, and they call no host
    function, tool, or gate of the caller's, as at any other close."""
    log = tmp_path / "calls.log"
    folder = tmp_path / "w"
    folder.mkdir()
    assert _child(AT_EXIT_CALLING, str(folder), str(log), "tools" if tools else "host") == [
        "exiting"
    ]
    assert not log.exists(), log.read_text()
    seen = (folder / "seen.txt").read_text().splitlines()
    assert seen[1 if tools else 0] == (SEEN_TOOL if tools else SEEN_HOST), seen


AT_EXIT_MOUNT = r"""
import asyncio, sys
import wasiverse
from wasiverse import Errno, Mount, Stat

log = sys.argv[1]


class Source:
    "A writable source that logs every write to a file the parent reads."

    def __init__(self):
        self.files = {}

    def stat(self, path):
        if path == "/":
            return Stat("dir", 0)
        return Stat("file", len(self.files[path])) if path in self.files else Errno.ENOENT

    def list(self, path):
        return [(p[1:], "file") for p in self.files] if path == "/" else Errno.ENOTDIR

    def read(self, path):
        return self.files.get(path, Errno.ENOENT)

    def write(self, path, data):
        self.files[path] = bytes(data)
        with open(log, "a") as f:
            f.write(f"{path} {bytes(data)!r}\n")

    def mkdir(self, path):
        return Errno.EPERM

    def remove(self, path):
        self.files.pop(path, None)

    def rmdir(self, path):
        return Errno.EPERM

    def rename(self, src, dst):
        self.files[dst] = self.files.pop(src)


asyncio.run(wasiverse.run_async("python", ["-c", "pass"]))
s = wasiverse.open_session(
    "python", mounts=[Mount(Source(), "/m", writable=True)], shutdown_timeout_s=60
)
s.run(
    "import os, atexit\n"
    "def h():\n    late = os.open('/m/late.txt', os.O_WRONLY | os.O_CREAT)\n"
    "    os.write(late, b'late')\n"
    "atexit.register(h)\n"
)
print("exiting")
"""


def test_a_shutdown_at_process_exit_still_writes_to_a_mount(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """After an async run in the same process, a session left open at exit runs its shutdown,
    and a file its exit handler wrote and never closed reaches the caller's mount."""
    log = tmp_path / "writes.log"
    assert _child(AT_EXIT_MOUNT, str(log)) == ["exiting"]
    assert "/late.txt b'late'" in log.read_text().splitlines(), log.read_text()


AT_EXIT_SAYING = r"""
import sys
import wasiverse

folder = sys.argv[1]
SAY = (
    "import atexit, sys\n"
    "def h():\n"
    "    print('said at exit', flush=True)\n"
    "    sys.stderr.write('said at exit\\n')\n"
    "    sys.stderr.flush()\n"
    "    with open(PATH, 'w') as f:\n"
    "        f.write('ran')\n"
    "atexit.register(h)\n"
)
grant = [wasiverse.Grant(folder, "/g", writable=True)]
s = wasiverse.open_session("python", grants=grant, shutdown_timeout_s=60)
s.run(SAY.replace("PATH", repr("/g/closed.txt")))
print("close gave", s.close())
t = wasiverse.open_session("python", grants=grant, shutdown_timeout_s=60)
t.run(SAY.replace("PATH", repr("/g/exited.txt")))
print("exiting")
"""


def test_what_a_shutdown_prints_is_dropped(artifacts_ready: Path, tmp_path: Path) -> None:
    """A close returns nothing, and a session has no output callback, so what the program's exit
    handlers print has nowhere to go: it is dropped, at a close and at the process's exit, and
    never reaches the host's own streams. The handlers still run to their end."""
    done = subprocess.run(
        [sys.executable, "-c", AT_EXIT_SAYING, str(tmp_path)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=300,
        cwd=REPO_ROOT,
        env={**os.environ},
    )
    assert done.returncode == 0, (done.returncode, done.stderr[-1500:])
    assert done.stdout.splitlines() == ["close gave None", "exiting"], done.stdout
    assert "said at exit" not in done.stderr, done.stderr
    assert (tmp_path / "closed.txt").read_text() == "ran"
    assert (tmp_path / "exited.txt").read_text() == "ran"


LEFT_OPEN_UNDER_PYTEST = r"""
import wasiverse

FOLDER = {folder!r}
kept = []


def test_leaves_a_session_open():
    s = wasiverse.open_session(
        "python", grants=[wasiverse.Grant(FOLDER, "/g", writable=True)], shutdown_timeout_s=60
    )
    s.run("import atexit\ndef h():\n    open('/g/ran.txt', 'w').write('ran')\natexit.register(h)\n")
    kept.append(s)
"""


@pytest.mark.parametrize("faulthandler", [True, False], ids=["faulthandler", "no-faulthandler"])
def test_a_session_left_open_at_the_end_of_a_pytest_run_ends_quietly(
    artifacts_ready: Path, tmp_path: Path, faulthandler: bool
) -> None:
    """pytest turns faulthandler off as its run ends, which puts back the handler the engine's
    went in front of. A session still open then is closed at exit with its shutdown skipped,
    the safer outcome, and nothing is written to the run's output. Without faulthandler the
    shutdown runs."""
    folder = tmp_path / "g"
    folder.mkdir()
    (tmp_path / "test_left_open.py").write_text(LEFT_OPEN_UNDER_PYTEST.format(folder=str(folder)))
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    plugins = [] if faulthandler else ["-p", "no:faulthandler"]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *plugins],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=300,
        cwd=tmp_path,
        env={**os.environ},
    )
    assert done.returncode == 0, (done.stdout[-1500:], done.stderr[-1500:])
    assert done.stderr == "", done.stderr
    assert "1 passed" in done.stdout, done.stdout
    assert "Error" not in done.stdout and "Traceback" not in done.stdout, done.stdout
    assert (folder / "ran.txt").exists() is not faulthandler


TURN_LEFT_OPEN = (
    "import _host, os, sys\n"
    "fd = os.open('/w/f.txt', os.O_WRONLY | os.O_CREAT | os.O_TRUNC)\n"
    "os.write(fd, b'data')\n"
    "_host.call(b'written')\n"
)
TURN_ENDINGS = {
    "the end of its code": ("", 0, None),
    "an uncaught exception": ("raise ValueError('x')\n", 1, None),
    "sys.exit": ("sys.exit(4)\n", 4, None),
    "os._exit": ("os._exit(3)\n", 3, "exit"),
    "out of fuel": ("while True:\n    pass\n", None, "out of fuel"),
    "timeout": ("while True:\n    pass\n", None, "timeout"),
    "cancelled": ("while True:\n    pass\n", None, "cancelled"),
    "out of file calls": ("while True:\n    os.stat('/w/f.txt')\n", None, "out of file calls"),
}


@pytest.mark.parametrize("ending", list(TURN_ENDINGS))
def test_a_turn_hands_its_open_files_writes_over_unless_it_is_stopped(
    artifacts_ready: Path, ending: str
) -> None:
    """A turn that ends itself, at the end of its code, by an error, by `sys.exit`, or by
    `os._exit`, hands the writes of a file it left open to the mount, as a run's exit does. Only
    a stop throws them away, and the turn's record names them. `os._exit` and a stop end the
    session, and the others leave it open."""
    code, exit_code, session_end = TURN_ENDINGS[ending]
    stopped = None if session_end in (None, "exit") else ending
    cancel = threading.Event()

    def host(frame: bytes) -> bytes:
        if ending == "cancelled":
            cancel.set()
        return b""

    source = LoggingSource()
    with wasiverse.open_session(
        "python",
        mounts=[wasiverse.Mount(source, "/w", writable=True)],
        on_host_call=host,
        max_file_calls=200 if ending == "out of file calls" else None,
    ) as s:
        done = s.run(
            TURN_LEFT_OPEN + code,
            cancel=cancel,
            timeout_s=3.0 if ending == "timeout" else 600,
            max_fuel=100_000_000 if ending == "out of fuel" else 10**12,
        )
        assert (done.exit_code, done.stopped, s.ended_reason) == (exit_code, stopped, session_end)
        assert done.files is not None
        if stopped is None:
            assert (done.files.refused, done.files.refused_total) == ((), 0)
            assert source.writes("/f.txt") == [b"", b"data"], source.log
        else:
            thrown = wasiverse.RefusedWrite(
                "/w", "close", ("/w/f.txt",), wasiverse.Errno.ECANCELED, "end", "stopped"
            )
            assert (done.files.refused, done.files.refused_total) == ((thrown,), 1)
            assert source.writes("/f.txt") == [b""], source.log
    assert source.writes("/f.txt")[-1] == (b"data" if stopped is None else b""), source.log


class AsyncLoggingSource(LoggingSource):
    """A `LoggingSource` whose `write` is a coroutine, as an async provider's is."""

    async def write(self, path: str, data: bytes) -> None:  # type: ignore[override]
        super().write(path, data)


QUIT_LEFT_OPEN = (
    "import atexit, os\n"
    "fd = os.open('/w/f.txt', os.O_WRONLY | os.O_CREAT | os.O_TRUNC)\n"
    "os.write(fd, b'data')\n"
)
QUIT_WAYS = ["run_async with an async provider", "a shutdown that hangs"]


@pytest.mark.parametrize("way", QUIT_WAYS)
def test_a_turn_that_quits_hands_its_open_files_writes_over_in_the_turn(
    artifacts_ready: Path, way: str
) -> None:
    """`exit()` ends the session, and the turn hands its open file's writes over before the
    shutdown runs, so they reach the mount where the shutdown cannot: where it cannot await an
    async provider, and when it runs past its time and is stopped."""
    source = AsyncLoggingSource() if "async provider" in way else LoggingSource()
    hangs = way == "a shutdown that hangs"
    code = QUIT_LEFT_OPEN + ("atexit.register(lambda: [0 for _ in iter(int, 1)])\n" * hangs)
    s = wasiverse.open_session(
        "python",
        mounts=[wasiverse.Mount(source, "/w", writable=True)],
        shutdown_timeout_s=1 if hangs else 5,
    )
    if way.startswith("run_async"):
        done = asyncio.run(s.run_async(code + "exit(5)\n"))
    else:
        done = s.run(code + "exit(5)\n")
    s.close()
    assert done.files is not None
    assert (done.exit_code, done.stopped, done.files.refused) == (5, None, ())
    assert s.ended_reason == "quit"
    assert source.writes("/f.txt")[:2] == [b"", b"data"], source.log
    assert source.files["/f.txt"] == b"data", source.log
    assert s.shutdown_outcome == ("stopped" if hangs else "finished")


class ThreadNotingSource(LoggingSource):
    """A `LoggingSource` that notes the thread of each write, and on the first write with bytes
    calls `on_first_write` and then takes `pause` seconds."""

    def __init__(self) -> None:
        super().__init__()
        self.writers: set[str] = set()
        self.on_first_write: Any = None
        self.pause = 1.0

    def write(self, path: str, data: bytes) -> None:
        self.writers.add(threading.current_thread().name)
        super().write(path, data)
        if data and self.on_first_write is not None:
            first, self.on_first_write = self.on_first_write, None
            first()
            time.sleep(self.pause)


class AsyncThreadNotingSource(ThreadNotingSource):
    """The same, with a `write` that is a coroutine."""

    async def write(self, path: str, data: bytes) -> None:  # type: ignore[override]
        self.writers.add(threading.current_thread().name)
        LoggingSource.write(self, path, data)
        if data and self.on_first_write is not None:
            first, self.on_first_write = self.on_first_write, None
            first()
            await asyncio.sleep(self.pause)


TWO_FILES_LEFT_OPEN = (
    "import os\n"
    "a = os.open('/w/a.txt', os.O_WRONLY | os.O_CREAT)\n"
    "b = os.open('/w/b.txt', os.O_WRONLY | os.O_CREAT)\n"
    "os.write(a, b'turn wrote a')\n"
    "os.write(b, b'turn wrote b')\n"
)


@pytest.mark.parametrize("way", ["run", "run_async", "run_async with an async provider"])
def test_a_close_during_the_turns_hand_over_leaves_the_mount_to_the_caller(
    artifacts_ready: Path, way: str
) -> None:
    """The program has ended its turn, and the turn hands its two open files over. A close from
    another thread lands while the caller is inside its mount for the first. The close does not
    wait for the caller, and calls the mount on no thread of its own: the caller serves the rest
    of the hand-over, its async provider awaited, and both files are kept."""
    source = AsyncThreadNotingSource() if "async provider" in way else ThreadNotingSource()
    s = wasiverse.open_session("python", mounts=[wasiverse.Mount(source, "/w", writable=True)])
    s.run("x = 1")
    closed_in: list[float] = []

    def close_soon() -> None:
        def close() -> None:
            time.sleep(0.2)
            at = time.monotonic()
            s.close()
            closed_in.append(time.monotonic() - at)

        threading.Thread(target=close, name="closer").start()

    source.on_first_write = close_soon
    with pytest.raises(wasiverse.SessionEnded):
        if way.startswith("run_async"):
            asyncio.run(s.run_async(TWO_FILES_LEFT_OPEN))
        else:
            s.run(TWO_FILES_LEFT_OPEN)
    while not closed_in:
        time.sleep(0.01)
    assert closed_in[0] < 0.5, closed_in
    assert source.writers == {"MainThread"}, source.writers
    assert source.files == {"/a.txt": b"turn wrote a", "/b.txt": b"turn wrote b"}, source.log
    assert s.ended_reason == "closed"


class InterruptingSource(LoggingSource):
    """A `LoggingSource` whose first write with bytes raises `KeyboardInterrupt`, as Ctrl-C
    landing in the caller's code does. A finished turn's sync of a file calls that write."""

    def __init__(self) -> None:
        super().__init__()
        self.armed = True

    def write(self, path: str, data: bytes) -> None:
        if data and self.armed:
            self.armed = False
            self.log.append(("interrupted", path, bytes(data)))
            raise KeyboardInterrupt
        super().write(path, data)


class AsyncInterruptingSource(InterruptingSource):
    """The same, with a `write` that is a coroutine."""

    async def write(self, path: str, data: bytes) -> None:  # type: ignore[override]
        InterruptingSource.write(self, path, data)


class StagingHandles:
    """A provider by handle that stages each file's writes and keeps them only at a close that
    commits, so `files` shows what it kept. Its first call of the method `interrupt` names
    raises `KeyboardInterrupt`: `write` while the program runs, or `sync` as a finished turn
    hands its files over. `log` names each write, sync, and close it is given."""

    def __init__(self, interrupt: str) -> None:
        self.files: dict[str, bytes] = {}
        self.staged: dict[int, tuple[str, bytearray]] = {}
        self.log: list[tuple[str, str, object]] = []
        self.interrupt = interrupt
        self.next = 1

    def _maybe_interrupt(self, method: str, path: str) -> None:
        if method == self.interrupt:
            self.interrupt = ""
            self.log.append(("interrupted", path, method))
            raise KeyboardInterrupt

    def open(self, path: str, **flags: Any) -> tuple[int, wasiverse.Stat]:
        handle, self.next = self.next, self.next + 1
        if path == "/":
            self.staged[handle] = ("/", bytearray())
            return handle, wasiverse.Stat("dir")
        self.files.setdefault(path, b"")
        self.staged[handle] = (path, bytearray(self.files[path]))
        return handle, wasiverse.Stat("file", len(self.files[path]))

    def read_at(self, handle: int, offset: int, max_bytes: int) -> bytes:
        return bytes(self.staged[handle][1][offset : offset + max_bytes])

    def write(
        self, handle: int, data: bytes, *, offset: int | None = None, append: bool = False
    ) -> int:
        path, buf = self.staged[handle]
        self._maybe_interrupt("write", path)
        at = len(buf) if append or offset is None else offset
        buf[at : at + len(data)] = data
        self.log.append(("write", path, bytes(data)))
        return len(data)

    def set_size(self, handle: int, size: int) -> None:
        del self.staged[handle][1][size:]

    def set_flags(self, handle: int, *, append: bool = False, nonblock: bool = False) -> None:
        return None

    def stat_handle(self, handle: int) -> wasiverse.Stat:
        path, buf = self.staged[handle]
        return wasiverse.Stat("dir" if path == "/" else "file", len(buf))

    def sync(self, handle: int, *, data_only: bool = False) -> None:
        path = self.staged[handle][0]
        self._maybe_interrupt("sync", path)
        self.log.append(("sync", path, None))

    def close(self, handle: int, *, commit: bool = True) -> None:
        # A close the caller left part way may already have released the handle, and a close
        # with no commit then comes for it again: it is done.
        if handle not in self.staged:
            return
        path, buf = self.staged.pop(handle)
        if path != "/":
            self.log.append(("close", path, commit))
            if commit:
                self.files[path] = bytes(buf)

    def readdir_page(
        self, handle: int, cursor: str | None = None, max_entries: int = 256
    ) -> tuple[list[tuple[str, str]], str | None]:
        return [], None

    def stat_path(
        self, path: str, *, follow_symlinks: bool = True
    ) -> wasiverse.Stat | wasiverse.Errno:
        if path == "/":
            return wasiverse.Stat("dir")
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]))
        return wasiverse.Errno.ENOENT

    def mkdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def remove(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def rmdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def rename(self, src: str, dst: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM


class AsyncStagingHandles(StagingHandles):
    """The same, with a `write`, a `sync`, and a `close` that are coroutines."""

    async def write(  # type: ignore[override]
        self, handle: int, data: bytes, *, offset: int | None = None, append: bool = False
    ) -> int:
        return StagingHandles.write(self, handle, data, offset=offset, append=append)

    async def sync(self, handle: int, *, data_only: bool = False) -> None:  # type: ignore[override]
        StagingHandles.sync(self, handle, data_only=data_only)

    async def close(self, handle: int, *, commit: bool = True) -> None:  # type: ignore[override]
        StagingHandles.close(self, handle, commit=commit)


def _staged(s: wasiverse.Session) -> tuple[int, int]:
    """The bytes a session's path adapter stages, and the open files it keeps."""
    dispatcher: Any = s._dispatcher  # type: ignore[attr-defined]
    adapter = dispatcher._adapters[1]
    return dispatcher.staging.staged_bytes, len(getattr(adapter, "_handles", {}))


INTERRUPTS = {
    "a path provider, under run": (InterruptingSource, "run"),
    "a path provider, under run_async": (InterruptingSource, "run_async"),
    "an async def path provider": (AsyncInterruptingSource, "run_async"),
    "a handle provider, in its sync, under run": (lambda: StagingHandles("sync"), "run"),
    "a handle provider, in its sync, under run_async": (
        lambda: StagingHandles("sync"),
        "run_async",
    ),
    "a handle provider, in its write as the program runs": (
        lambda: StagingHandles("write"),
        "run",
    ),
    "an async def handle provider, in its sync": (
        lambda: AsyncStagingHandles("sync"),
        "run_async",
    ),
}


@pytest.mark.parametrize("case", list(INTERRUPTS))
def test_a_turn_its_caller_leaves_by_an_interrupt_keeps_only_what_was_handed_over(
    artifacts_ready: Path, case: str
) -> None:
    """Ctrl-C lands in the caller's code for the first of two files, as the finished turn hands
    them over, or in the program's first write. The caller answers that call no more, so the
    session ends `closed` as the interrupt is raised, and a later turn finds it ended. Nothing
    was fully handed over, so neither file keeps the turn's bytes: no more is written or synced,
    a provider by handle is told to close each file with no commit, and a path provider is
    asked for nothing, its staged bytes let go of."""
    make, way = INTERRUPTS[case]
    source: Any = make()
    opened = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("python", mounts=[wasiverse.Mount(source, "/w", writable=True)])
    s.run("x = 1")
    with pytest.raises(KeyboardInterrupt):
        if way == "run_async":
            asyncio.run(s.run_async(TWO_FILES_LEFT_OPEN))
        else:
            s.run(TWO_FILES_LEFT_OPEN)
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "skipped")
    assert wasiverse.stats()["sessions_open"] == opened
    with pytest.raises(wasiverse.SessionEnded):
        s.run("1")
    assert source.files == {"/a.txt": b"", "/b.txt": b""}, source.log
    after = source.log[[e[0] for e in source.log].index("interrupted") + 1 :]
    if isinstance(source, AsyncStagingHandles):
        # Its close cannot be awaited on the thread that leaves, so it is told nothing.
        assert after == [], source.log
    elif isinstance(source, StagingHandles):
        assert after == [("close", "/a.txt", False), ("close", "/b.txt", False)], source.log
        assert source.staged == {}, source.log
    else:
        assert after == [], source.log
        assert _staged(s) == (0, 0)


class StallingSource(AsyncLoggingSource):
    """An async path provider whose first write with bytes waits far past any test's time."""

    def __init__(self) -> None:
        super().__init__()
        self.armed = True

    async def write(self, path: str, data: bytes) -> None:  # type: ignore[override]
        if data and self.armed:
            self.armed = False
            self.log.append(("stalled", path, bytes(data)))
            await asyncio.sleep(60)
        await super().write(path, data)


class StallingHandles(AsyncStagingHandles):
    """An async provider by handle whose first sync waits far past any test's time."""

    async def sync(self, handle: int, *, data_only: bool = False) -> None:  # type: ignore[override]
        if self.interrupt == "sync":
            self.interrupt = ""
            self.log.append(("stalled", self.staged[handle][0], None))
            await asyncio.sleep(60)
        await super().sync(handle, data_only=data_only)


SPINS = TWO_FILES_LEFT_OPEN + "while True: pass\n"
TIMEOUTS = {
    "a path provider, as the program runs": (LoggingSource, SPINS),
    "a handle provider, as the program runs": (lambda: StagingHandles(""), SPINS),
    "an async def path provider, as the program runs": (AsyncLoggingSource, SPINS),
    "an async def path provider, as the turn hands its files over": (
        StallingSource,
        TWO_FILES_LEFT_OPEN,
    ),
    "an async def handle provider, as the turn hands its files over": (
        lambda: StallingHandles("sync"),
        TWO_FILES_LEFT_OPEN,
    ),
}


@pytest.mark.parametrize("case", list(TIMEOUTS))
def test_a_turn_a_timeout_cancels_ends_with_the_session_and_keeps_none_of_its_files(
    artifacts_ready: Path, case: str
) -> None:
    """`asyncio.wait_for` gives up on a turn with two mount files open, while its program spins
    or while an async provider waits in the turn's hand-over. The session ends `closed` as the
    timeout is raised, and neither file keeps the turn's bytes: a provider by handle that can be
    called on the leaving thread is told to close each with no commit, and a path provider's
    staged bytes are let go of."""
    make, code = TIMEOUTS[case]
    source: Any = make()
    opened = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("python", mounts=[wasiverse.Mount(source, "/w", writable=True)])
    s.run("x = 1")

    async def turn() -> None:
        await asyncio.wait_for(s.run_async(code), 2)

    with pytest.raises(TimeoutError):
        asyncio.run(turn())
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "skipped")
    assert wasiverse.stats()["sessions_open"] == opened
    with pytest.raises(wasiverse.SessionEnded):
        s.run("1")
    assert source.files == {"/a.txt": b"", "/b.txt": b""}, source.log
    if type(source) is StagingHandles:
        closes = [e for e in source.log if e[0] == "close"]
        assert closes == [("close", "/a.txt", False), ("close", "/b.txt", False)], source.log
    elif not isinstance(source, StagingHandles):
        assert _staged(s) == (0, 0)


def test_a_timeout_at_the_last_files_hand_over_runs_no_shutdown_and_commits_nothing(
    artifacts_ready: Path,
) -> None:
    """The turn holds `/h/x.txt` on a blocking provider by handle and `/w/a.txt` on an async
    path provider, which waits in the turn's hand-over of `a`, the last file it hands over. A
    timeout of the caller's own gives the turn up there. The sync of `x` was answered before,
    so it stays with its provider, and `x` is then closed with no commit. Nothing is
    committed after the caller left, and the shutdown does not run."""
    handles = StagingHandles("")
    stalling = StallingSource()
    s = wasiverse.open_session(
        "python",
        mounts=[
            wasiverse.Mount(handles, "/h", writable=True),
            wasiverse.Mount(stalling, "/w", writable=True),
        ],
    )
    s.run("x = 1")
    code = (
        "import os\n"
        "x = os.open('/h/x.txt', os.O_WRONLY | os.O_CREAT)\n"
        "os.write(x, b'turn wrote x')\n"
        "a = os.open('/w/a.txt', os.O_WRONLY | os.O_CREAT)\n"
        "os.write(a, b'turn wrote a')\n"
    )

    async def turn() -> None:
        await asyncio.wait_for(s.run_async(code), 2)

    with pytest.raises(TimeoutError):
        asyncio.run(turn())
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "skipped")
    assert [e for e in handles.log if e[0] == "close"] == [("close", "/x.txt", False)], handles.log
    assert handles.files == {"/x.txt": b""}, handles.log
    assert stalling.files == {"/a.txt": b""}, stalling.log
    assert _staged(s) == (0, 0)


class LeavingSource(LoggingSource):
    """A path provider whose write of `at` with bytes, the last file a finished turn hands
    over, makes the caller leave: `leave` is called there, and with `inside` the write then
    waits far past any test's time. `mix` names which methods are `async def`: none, `write`,
    or all of `stat`, `list`, `read`, and `write`."""

    def __init__(self, mix: str, inside: bool) -> None:
        super().__init__()
        self.at = "/b.txt"
        self.inside = inside
        self.leave: Any = None
        self.left_at: int | None = None
        if mix == "all":
            self.stat = self._async(LoggingSource.stat)  # type: ignore[method-assign]
            self.list = self._async(LoggingSource.list)  # type: ignore[method-assign]
            self.read = self._async(LoggingSource.read)  # type: ignore[method-assign]
        if mix in ("write", "all"):
            self.write = self._async_write  # type: ignore[method-assign,assignment]

    def _async(self, method: Any) -> Any:
        async def call(path: str) -> Any:
            return method(self, path)

        return call

    def _leaves(self, path: str, data: bytes) -> bool:
        if data and path == self.at and self.left_at is None:
            self.left_at = len(self.log)
            self.leave()
            return True
        return False

    def write(self, path: str, data: bytes) -> None:
        self._leaves(path, data)
        super().write(path, data)

    async def _async_write(self, path: str, data: bytes) -> None:
        if self._leaves(path, data) and self.inside:
            await asyncio.sleep(60)
        LoggingSource.write(self, path, data)


class LeavingHandles(StagingHandles):
    """A provider by handle whose sync of `/b.txt`, the last file a finished turn hands over,
    makes the caller leave, as `LeavingSource`'s write does. `mix` names which methods are
    `async def`: none, `sync` and `close`, or all it serves."""

    def __init__(self, mix: str, inside: bool) -> None:
        super().__init__("")
        self.inside = inside
        self.leave: Any = None
        self.left_at: int | None = None
        if mix in ("sync and close", "all"):
            self.sync = self._async_sync  # type: ignore[method-assign,assignment]
            self.close = self._async_close  # type: ignore[method-assign,assignment]
        if mix == "all":
            for name in ("open", "write", "stat_handle", "stat_path", "read_at"):
                setattr(self, name, self._async(getattr(StagingHandles, name)))

    def _async(self, method: Any) -> Any:
        async def call(*args: Any, **kwargs: Any) -> Any:
            return method(self, *args, **kwargs)

        return call

    def _leaves(self, handle: int) -> bool:
        if self.staged[handle][0] == "/b.txt" and self.left_at is None:
            self.left_at = len(self.log)
            self.leave()
            return True
        return False

    def sync(self, handle: int, *, data_only: bool = False) -> None:
        self._leaves(handle)
        super().sync(handle, data_only=data_only)

    async def _async_sync(self, handle: int, *, data_only: bool = False) -> None:
        if self._leaves(handle) and self.inside:
            await asyncio.sleep(60)
        StagingHandles.sync(self, handle, data_only=data_only)

    async def _async_close(self, handle: int, *, commit: bool = True) -> None:
        StagingHandles.close(self, handle, commit=commit)


LEAVES = {
    f"{kind} {mix}, {where}, by {how}": (kind, mix, where == "inside its await", how)
    for kind, mixes in (
        ("a path provider with", ("no async def", "write async def", "all async def")),
        (
            "a provider by handle with",
            ("no async def", "sync and close async def", "all async def"),
        ),
    )
    for mix in mixes
    for where in (
        ("after it answers",) if mix == "no async def" else ("after it answers", "inside its await")
    )
    for how in (("a cancel", "Ctrl-C") if mix == "no async def" else ("a cancel",))
}


@pytest.mark.parametrize("case", list(LEAVES))
def test_a_caller_that_leaves_at_the_last_files_hand_over_commits_nothing(
    artifacts_ready: Path, case: str
) -> None:
    """The turn holds `/h/x.txt` on a blocking provider by handle, and `/w/a.txt` and
    `/w/b.txt`. The caller leaves at the hand-over of `b`, the last: its task is cancelled, or
    Ctrl-C lands, from inside the provider, either while the provider awaits or once it has
    answered and the program steps on to the turn's end. Whichever await the leave finds, the
    shutdown is skipped, nothing more is written or synced, and each file still open on a
    provider by handle is closed once with `commit` false."""
    kind, mix, inside, how = LEAVES[case]
    mix = mix.removesuffix(" async def").replace("no", "none")
    handles = StagingHandles("")
    source: Any = LeavingSource(mix, inside) if "path" in kind else LeavingHandles(mix, inside)
    s = wasiverse.open_session(
        "python",
        mounts=[
            wasiverse.Mount(handles, "/h", writable=True),
            wasiverse.Mount(source, "/w", writable=True),
        ],
    )
    s.run("x = 1")
    code = (
        "import os\n"
        "x = os.open('/h/x.txt', os.O_WRONLY | os.O_CREAT)\n"
        "os.write(x, b'turn wrote x')\n" + TWO_FILES_LEFT_OPEN.removeprefix("import os\n")
    )
    if how == "Ctrl-C":
        source.leave = lambda: os.kill(os.getpid(), signal.SIGINT)
        with pytest.raises(KeyboardInterrupt):
            s.run(code)
    else:

        async def turn() -> None:
            task = asyncio.ensure_future(s.run_async(code))
            source.leave = task.cancel
            await task

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(turn())
    assert source.left_at is not None, source.log
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "skipped"), handles.log
    assert [e for e in handles.log if e[0] == "close"] == [("close", "/x.txt", False)], handles.log
    assert handles.files == {"/x.txt": b""}, handles.log
    after = source.log[source.left_at :]
    if isinstance(source, LeavingHandles):
        assert [e for e in after if e[0] != "close"] == [("sync", "/b.txt", None)] * (not inside)
        closes = [e for e in after if e[0] == "close"]
        if mix == "none":
            assert closes == [("close", "/a.txt", False), ("close", "/b.txt", False)], source.log
        assert all(commit is False for _, _, commit in closes), source.log
        assert source.files == {"/a.txt": b"", "/b.txt": b""}, source.log
    else:
        assert after == [("write", "/b.txt", b"turn wrote b")] * (not inside), source.log
        assert _staged(s) == (0, 0)


class RunLeavingHandles(StagingHandles):
    """A provider by handle for a one-shot run whose call `at`, a `(method, path)`, makes the
    caller leave, as `LeavingHandles` does. With `asynchronous`, its `write` and `close` are
    `async def`, and with `inside` the call waits far past any test's time once it has left."""

    def __init__(self, at: tuple[str, str], asynchronous: bool, inside: bool) -> None:
        super().__init__("")
        self.at = at
        self.inside = inside
        self.leave: Any = None
        self.left_at: int | None = None
        if asynchronous:
            self.write = self._async_write  # type: ignore[method-assign,assignment]
            self.close = self._async_close  # type: ignore[method-assign,assignment]

    def _leaves(self, method: str, handle: int) -> bool:
        if (method, self.staged[handle][0]) == self.at and self.left_at is None:
            self.left_at = len(self.log)
            self.leave()
            return True
        return False

    def write(
        self, handle: int, data: bytes, *, offset: int | None = None, append: bool = False
    ) -> int:
        self._leaves("write", handle)
        return super().write(handle, data, offset=offset, append=append)

    def close(self, handle: int, *, commit: bool = True) -> None:
        if handle in self.staged:
            self._leaves("close", handle)
        super().close(handle, commit=commit)

    async def _async_write(
        self, handle: int, data: bytes, *, offset: int | None = None, append: bool = False
    ) -> int:
        if self._leaves("write", handle) and self.inside:
            await asyncio.sleep(60)
        return StagingHandles.write(self, handle, data, offset=offset, append=append)

    async def _async_close(self, handle: int, *, commit: bool = True) -> None:
        if handle in self.staged and self._leaves("close", handle) and self.inside:
            await asyncio.sleep(60)
        StagingHandles.close(self, handle, commit=commit)


RUN_LEAVES = {
    "at its exit's close of a, after a blocking provider answers": (
        ("close", "/a.txt"),
        False,
        False,
    ),
    "at its exit's close of a, inside an async def close": (("close", "/a.txt"), True, True),
    "at its exit's close of a, after an async def close answers": (
        ("close", "/a.txt"),
        True,
        False,
    ),
    "at a write while the program runs, after a blocking provider answers": (
        ("write", "/b.txt"),
        False,
        False,
    ),
}


@pytest.mark.parametrize("case", list(RUN_LEAVES))
def test_a_run_its_caller_leaves_commits_nothing_after_and_closes_its_open_files(
    artifacts_ready: Path, case: str
) -> None:
    """A one-shot `run_async` leaves `x`, `a`, and `b` open on a provider by handle at its exit,
    which closes them in that order, each with `commit`. Its task is cancelled from inside the
    provider. What the provider answered before is kept, nothing is written or committed after,
    and each file still open is closed once with `commit` false, as a session's turn is."""
    at, asynchronous, inside = RUN_LEAVES[case]
    source = RunLeavingHandles(at, asynchronous, inside)
    code = (
        "import os\n"
        "x = os.open('/w/x.txt', os.O_WRONLY | os.O_CREAT)\n"
        "os.write(x, b'turn wrote x')\n" + TWO_FILES_LEFT_OPEN.removeprefix("import os\n")
    )

    async def run() -> None:
        task = asyncio.ensure_future(
            wasiverse.run_async(
                "python", ["-c", code], mounts=[wasiverse.Mount(source, "/w", writable=True)]
            )
        )
        source.leave = task.cancel
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert source.left_at is not None, source.log
    # The call the caller left at, where the provider answered it, comes first; every call after
    # it is a close with no commit.
    left, after = (
        source.log[: source.left_at + 1 - inside],
        source.log[source.left_at + 1 - inside :],
    )
    assert all(method == "close" and commit is False for method, _, commit in after), source.log
    kept = {path for method, path, commit in left if method == "close" and commit}
    assert source.files == {
        path: b"turn wrote " + path[1:2].encode() if path in kept else b""
        for path in ("/x.txt", "/a.txt", "/b.txt")
    }, source.log
    if not asynchronous:
        closed = [path for _, path, _ in after]
        assert sorted(closed) == sorted({"/x.txt", "/a.txt", "/b.txt"} - kept), source.log
        assert source.staged == {}, source.log


@pytest.mark.parametrize("asynchronous", [False, True], ids=["blocking", "async def"])
def test_a_second_close_of_a_released_handle_is_no_fault(asynchronous: bool) -> None:
    """A close the caller was inside when it left may have taken effect, and a close with
    `commit` false may then come for the same handle. A provider that answers it with nothing
    gets a plain answer: the adapter records no fault and raises nothing."""
    from wasiverse import _mounts

    source: Any = AsyncStagingHandles("") if asynchronous else StagingHandles("")
    adapter = _mounts._HandleMountAdapter(wasiverse.Mount(source, "/w", writable=True))
    request = {"op": "close", "mount_id": 1, "handle": 7, "commit": False}
    if asynchronous:
        reply = asyncio.run(adapter.handle_async(0, request))
    else:
        reply = adapter.handle_sync(0, request)
    assert reply == {"seq": 0, "kind": "fs", "reply": "unit"}, reply


THREE_FILES_LEFT_OPEN = "import os\n" + "".join(
    f"{n} = os.open('/w/{n}.txt', os.O_WRONLY | os.O_CREAT)\nos.write({n}, b'turn wrote {n}')\n"
    for n in "abc"
)


class CancellingSource(LoggingSource):
    """A path provider that sets `cancel` from inside its write of `/a.txt` with bytes, the first
    of the three files a finished turn or an exit hands over, once it has kept it."""

    def __init__(self, cancel: threading.Event) -> None:
        super().__init__()
        self.cancel = cancel
        self.cancelled_at: int | None = None

    def write(self, path: str, data: bytes) -> None:
        super().write(path, data)
        if data and path == "/a.txt" and self.cancelled_at is None:
            self.cancelled_at = len(self.log)
            self.cancel.set()


class CancellingHandles(StagingHandles):
    """A provider by handle that sets `cancel` from inside the hand-over's call for `/a.txt`, the
    first of three files: its sync in a turn, its close in a run's exit, once it has answered."""

    def __init__(self, cancel: threading.Event) -> None:
        super().__init__("")
        self.cancel = cancel
        self.cancelled_at: int | None = None

    def _cancels(self, path: str) -> None:
        if path == "/a.txt" and self.cancelled_at is None:
            self.cancelled_at = len(self.log)
            self.cancel.set()

    def sync(self, handle: int, *, data_only: bool = False) -> None:
        super().sync(handle, data_only=data_only)
        self._cancels(self.staged[handle][0])

    def close(self, handle: int, *, commit: bool = True) -> None:
        path = self.staged[handle][0] if handle in self.staged else ""
        super().close(handle, commit=commit)
        if commit:
            self._cancels(path)


@pytest.mark.parametrize("kind", ["a path provider", "a provider by handle"])
@pytest.mark.parametrize("call", ["a session's turn", "a one-shot run"])
def test_a_cancel_during_the_hand_over_stops_it_and_closes_each_open_file(
    artifacts_ready: Path, call: str, kind: str
) -> None:
    """The program leaves `a`, `b`, and `c` open, and its turn returns, or its run exits. The
    caller's `cancel` is set from inside the provider's call for `a`, the first file handed
    over. What the provider answered stays answered: `a`'s write, sync, or committing close.
    No file call reaches the mount after it but a close with `commit` false for each file still
    open. The call is stopped `cancelled`, and a session ends with it, its shutdown skipped."""
    cancel = threading.Event()
    source: Any = CancellingSource(cancel) if "path" in kind else CancellingHandles(cancel)
    mounts = [wasiverse.Mount(source, "/w", writable=True)]
    if call == "a one-shot run":
        r = wasiverse.run("python", ["-c", THREE_FILES_LEFT_OPEN], mounts=mounts, cancel=cancel)
    else:
        s = wasiverse.open_session("python", mounts=mounts)
        s.run("x = 1")
        r = s.run(THREE_FILES_LEFT_OPEN, cancel=cancel)
        assert (s.ended_reason, s.shutdown_outcome) == ("cancelled", "skipped"), source.log
        assert _staged(s) == (0, 0)
    assert r.stopped == "cancelled", (r, source.log)
    assert source.cancelled_at is not None, source.log
    after = source.log[source.cancelled_at :]
    if isinstance(source, CancellingHandles):
        assert after == [("close", f"/{n}.txt", False) for n in "abc"[call == "a one-shot run" :]]
        assert source.staged == {}, source.log
        kept = {"/a.txt": b"turn wrote a"} if call == "a one-shot run" else {}
        assert source.files == {"/a.txt": b"", "/b.txt": b"", "/c.txt": b"", **kept}, source.log
    else:
        assert after == [], source.log
        assert source.files["/a.txt"] == b"turn wrote a", source.log
        assert source.files.get("/b.txt", b"") == source.files.get("/c.txt", b"") == b""


class ShutdownCancellingHandles(CancellingHandles):
    """A provider by handle that sets `cancel` only from inside the committing close of `/a.txt`,
    which a quit's shutdown makes once the turn has synced its files."""

    def sync(self, handle: int, *, data_only: bool = False) -> None:
        StagingHandles.sync(self, handle, data_only=data_only)


def test_a_cancel_during_a_quits_shutdown_stops_the_turn_cancelled(artifacts_ready: Path) -> None:
    """The turn leaves `a`, `b`, and `c` open and quits, so the program's shutdown runs before the
    turn's result is made, and closes them. The caller's `cancel` is set from inside the
    committing close of `a`. What the provider answered stays answered, `b` and `c` are closed
    with `commit` false, and the turn and the session end `cancelled`, the shutdown cut short."""
    cancel = threading.Event()
    source = ShutdownCancellingHandles(cancel)
    s = wasiverse.open_session("python", mounts=[wasiverse.Mount(source, "/w", writable=True)])
    s.run("x = 1")
    r = s.run(THREE_FILES_LEFT_OPEN + "exit(5)\n", cancel=cancel)
    assert source.cancelled_at is not None, source.log
    assert source.log[source.cancelled_at :] == [("close", f"/{n}.txt", False) for n in "bc"]
    assert r.stopped == "cancelled", (r, source.log)
    assert (s.ended_reason, s.shutdown_outcome) == ("cancelled", "stopped"), source.log
    assert source.files == {"/a.txt": b"turn wrote a", "/b.txt": b"", "/c.txt": b""}
