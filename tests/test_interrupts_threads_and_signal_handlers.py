"""A program that never calls back, on a host that interrupts it, or a host whose threads and
signal handlers are not what the sandbox would choose.

Ctrl-C must stop a program that computes or sleeps and never returns to the host. A caller on a
thread with a small stack must still run a program that recurses. The host's own code (the door,
a provider, a tool) runs on the caller's thread in the caller's context. And a host that turns on
faulthandler, or sets its own handler for a signal the engine uses, must survive a program that
traps. Each check that sends a signal or changes a handler runs in a child process, so a failure
ends the child and not the test run.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import signal
import sqlite3
import threading
from typing import Any

import pytest
import wasiverse
from wasiverse import Mount, Stat
from wasiverse.tools import tool

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._hostile_programs import run_child

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")

# A child that arranges a Ctrl-C a second after its program starts waiting: at the host door, at
# the gate before a tool, or as a session's turn begins. The program then computes, sleeps, or
# waits in a tool that never returns; nothing but the interrupt can end it.
CTRL_C_CHILD = r"""
import _thread, signal, sys, threading, time
import wasiverse
from wasiverse.tools import tool
row = sys.argv[1]
main = threading.main_thread().ident
if row.startswith("raising"):
    def handler(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, handler)
    interrupt = lambda: signal.pthread_kill(main, signal.SIGINT)
else:
    signal.signal(signal.SIGINT, signal.default_int_handler)
    interrupt = _thread.interrupt_main
def later():
    threading.Timer(1.0, interrupt).start()
never = threading.Event()
@tool
def block() -> str:
    "Wait for an event nobody sets."
    never.wait()
    return "never"
def host(request):
    later()
    return b"go"
GO = "import _host\n_host.call(b'go')\n"
kw = {"timeout_s": None}
if row.endswith("tool"):
    def gate(call):
        later()
        return True
    code = "from host import tools\ntools.block()"
    kw.update(tools=[block], gate=gate)
else:
    code = GO + ("import time\ntime.sleep(10**6)" if row.endswith("sleep") else "while True: pass")
    kw.update(on_host_call=host)
if row.startswith("raising"):
    kw["cancel"] = threading.Event()
started = time.monotonic()
try:
    if row == "default-turn":
        with wasiverse.open_session("python", timeout_s=None, on_host_call=host) as s:
            s.run(code)
    else:
        wasiverse.run("python", ["-c", code], **kw)
    print("returned", flush=True)
except KeyboardInterrupt:
    print("interrupted", flush=True)
signal.signal(signal.SIGINT, signal.default_int_handler)
print("next", wasiverse.run("python", ["-c", "print(1)"]).stdout.decode().strip(), flush=True)
"""


@pytest.mark.parametrize(
    "row",
    [
        "default",
        "default-sleep",
        "default-turn",
        "default-tool",
        "raising",
        "raising-sleep",
        "raising-tool",
    ],
)
def test_ctrl_c_stops_a_program_that_never_calls_back(row: str) -> None:
    """On the main thread with no deadline, a Ctrl-C stops a program that computes, sleeps, or
    waits in a tool, through run or a session's turn, with Python's own handler or with a handler
    of the caller's that raises KeyboardInterrupt (beside a cancel event that is never set): the
    call raises KeyboardInterrupt, and the next run works."""
    out = run_child(CTRL_C_CHILD, row, timeout=120)
    assert out.returncode == 0, (row, out.returncode, out.stderr[-1500:])
    assert out.stdout.strip().splitlines()[-2:] == ["interrupted", "next 1"], (row, out.stdout)


# A child that makes many short calls on its main thread, and says how many watchers for Ctrl-C
# they started. Then a Ctrl-C stops a call, over and over, and the call after it runs to its end.
# A forked child of it, which can make no call, ends with no socket left open.
ONE_WATCHER = r"""
import os, signal, sys, threading, warnings
import wasiverse
warnings.simplefilter("ignore", DeprecationWarning)  # a fork beside another thread
warnings.simplefilter("error", ResourceWarning)
signal.signal(signal.SIGINT, signal.default_int_handler)
started, start = [], threading.Thread.start
def counted(self):
    started.append(self.name)
    start(self)
threading.Thread.start = counted
def short():
    return wasiverse.run("jq", ["-n", "1"]).stdout == b"1\n"
def held(request):
    signal.raise_signal(signal.SIGINT)
    return b""
def stopped():
    try:
        wasiverse.run("python", ["-c", "import _host; _host.call(b'')"], on_host_call=held)
    except KeyboardInterrupt:
        return True
def rows():
    fds = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
    del started[:]
    ok = all([short() for _ in range(20)])
    calls = started.count("wasiverse-interrupt")
    ok = ok and all([stopped() and short() for _ in range(20)])
    left = len(os.listdir("/proc/self/fd")) - fds if fds else 0
    print(ok, calls <= 1, left <= 2, flush=True)
short()
rows()
if hasattr(os, "fork") and (pid := os.fork()) != 0:
    os.waitpid(pid, 0)
"""


def test_calls_on_the_main_thread_share_one_watcher_for_ctrl_c() -> None:
    """A call on the main thread starts no thread of its own to watch for Ctrl-C, which would
    take longer than a short run. One that is stopped by Ctrl-C leaves nothing that could stop
    the call after it."""
    out = run_child(ONE_WATCHER, timeout=120)
    assert (out.returncode, out.stderr) == (0, ""), out.stderr[-1500:]
    assert out.stdout == "True True True\n"


# A child in which a Ctrl-C comes as soon as a call hears of signals, and how many watchers the
# call after it starts. The one that heard of the Ctrl-C may tell of it late, so it serves no more.
AS_IT_BEGINS = r"""
import signal, threading
import wasiverse
signal.signal(signal.SIGINT, signal.default_int_handler)
started, start, hear = [], threading.Thread.start, signal.set_wakeup_fd
def counted(self):
    started.append(self.name)
    start(self)
threading.Thread.start = counted
def short():
    return wasiverse.run("jq", ["-n", "1"])
def heard(fd, **options):
    before = hear(fd, **options)
    if options:
        signal.raise_signal(signal.SIGINT)
    return before
def stopped():
    signal.set_wakeup_fd = heard
    try:
        short()
    except KeyboardInterrupt:
        return True
    finally:
        signal.set_wakeup_fd = hear
short()
for _ in range(20):
    ok = stopped()
    del started[:]
    print(ok, short().stopped, started.count("wasiverse-interrupt"), flush=True)
"""


def test_a_ctrl_c_as_a_call_begins_stops_that_call_alone() -> None:
    out = run_child(AS_IT_BEGINS, timeout=120)
    assert (out.returncode, out.stderr) == (0, ""), out.stderr[-1500:]
    assert out.stdout.splitlines() == ["True None 1"] * 20


# A child in which the system once refuses the watcher its thread. Two calls later comes a Ctrl-C.
NO_THREAD_ONCE = r"""
import signal, threading, time
import wasiverse
signal.signal(signal.SIGINT, signal.default_int_handler)
start = threading.Thread.start
def refused(self):
    if self.name == "wasiverse-interrupt":
        raise RuntimeError("can't start new thread")
    start(self)
threading.Thread.start = refused
try:
    wasiverse.run("jq", ["-n", "1"])
except RuntimeError as e:
    print(e)
threading.Thread.start = start
print(wasiverse.run("jq", ["-n", "1"]).stopped)
main = threading.main_thread().ident
sent = []
def ctrl_c(chunk):
    sent.append(time.monotonic() + 0.5)
    threading.Timer(0.5, signal.pthread_kill, (main, signal.SIGINT)).start()
try:
    code = "print(flush=True)\nwhile True: pass"
    wasiverse.run("python", ["-c", code], on_output=ctrl_c, timeout_s=40)
except KeyboardInterrupt:
    print("KeyboardInterrupt", time.monotonic() - sent[0] < 20)
"""


@pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="a signal is sent to a thread")
def test_a_watcher_that_got_no_thread_serves_no_later_call() -> None:
    """A Ctrl-C that nobody hears of stops nothing, and the program runs on to its time limit."""
    out = run_child(NO_THREAD_ONCE, timeout=120)
    assert (out.returncode, out.stderr) == (0, ""), out.stderr[-1500:]
    assert out.stdout.splitlines() == ["can't start new thread", "None", "KeyboardInterrupt True"]


# A child whose handler raises at each place of a call where Python may run one, which is where a
# function begins and where one written in C has returned. The call after each says what it left.
A_HANDLER_THAT_RAISES = r"""
import collections, os, signal, sys, threading, time
import wasiverse
from wasiverse.tools import tool
class Stop(BaseException):
    pass
@tool
def one() -> int:
    "Say one."
    return 1
def call():
    code = "from host import tools; print(tools.one())"
    return wasiverse.run("python", ["-c", code], tools=[one])
ours = os.path.dirname(wasiverse.__file__)
places, stop_at, where = 0, None, []
def at(frame, event, arg):
    global places
    if event in ("call", "c_return") and frame.f_code.co_filename.startswith(ours):
        places += 1
        if places == stop_at:
            where[:] = [frame.f_code.co_name, frame.f_lineno, event, str(arg)]
            raise Stop
def traced():
    global places
    places = 0
    sys.setprofile(at)
    try:
        call()
    except Stop:
        return True
    finally:
        sys.setprofile(None)
    return False
def threads():
    return collections.Counter(thread.name for thread in threading.enumerate())
def settled():
    deadline = time.monotonic() + 5
    while threads() != alone and time.monotonic() < deadline:
        time.sleep(0.001)
    return threads() == alone
call()
time.sleep(0.5)
alone = threads()
fds = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
traced()
every = places
left = []
for stop_at in range(1, every + 1):
    ok = traced() and signal.set_wakeup_fd(-1) == -1
    if not ok or call().stdout.strip() != b"1" or not settled():
        left.extend(where)
        break
grown = len(os.listdir("/proc/self/fd")) - fds if fds else 0
print(every > 50, left, grown, dict(threads() - alone))
"""


def test_a_handler_that_raises_anywhere_in_a_call_leaves_it_and_no_thread() -> None:
    """What it raises reaches the caller. A thread that a call was kept from closing would stay
    for the life of the process."""
    out = run_child(A_HANDLER_THAT_RAISES, timeout=300)
    assert (out.returncode, out.stderr) == (0, ""), out.stderr[-1500:]
    assert out.stdout == "True [] 0 {}\n"


# A child whose threads have 256 KiB of stack: the program frees a 20,000-deep list, or recurses
# through __repr__, from a run on such a thread, a session on one, or run_async on an executor
# of them.
SMALL_CALLER = r"""
import asyncio, concurrent.futures, sys, threading
import wasiverse
row = sys.argv[1]
FREE = "x = []\nfor i in range(20000): x = [x]\ndel x\nprint('ok')"
REPR = ("class A:\n    def __repr__(self): return repr(self)\n"
        "try:\n    repr(A())\nexcept RecursionError:\n    print('RecursionError')")
code = FREE if row.endswith("free") else REPR
out = {}
threading.stack_size(256 * 1024)
if row.startswith("thread"):
    t = threading.Thread(target=lambda: out.update(d=wasiverse.run("python", ["-c", code])))
    t.start(); t.join()
elif row.startswith("session"):
    def turn():
        with wasiverse.open_session("python") as s:
            out.update(d=s.run(code))
    t = threading.Thread(target=turn)
    t.start(); t.join()
else:
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        out["d"] = asyncio.run(wasiverse.run_async("python", ["-c", code], executor=pool))
d = out["d"]
print(d.exit_code, d.stopped, d.stdout.decode().strip(), flush=True)
"""


@pytest.mark.parametrize(
    "row",
    [
        "thread-free",
        "thread-repr",
        "session-free",
        "session-repr",
        "executor-free",
        "executor-repr",
    ],
)
def test_a_program_cannot_overrun_a_small_calling_thread(row: str) -> None:
    """A caller whose threads have 256 KiB of stack (musl gives 128 KiB) runs a program that
    frees a 20,000-deep list, or recurses through __repr__, to its end."""
    out = run_child(SMALL_CALLER, row, timeout=120)
    assert out.returncode == 0, (row, out.returncode, out.stderr[-1500:])
    want = "ok" if row.endswith("free") else "RecursionError"
    assert out.stdout.strip().splitlines()[-1] == f"0 None {want}", (row, out.stdout)


def test_host_code_runs_on_the_callers_thread_in_its_context() -> None:
    """The door host and every provider method (a generator listing that uses the caller's
    sqlite3 connection, which refuses any other thread; methods served through __getattr__; a
    read's buffer; an answer's __bytes__) run on the thread that called, and see its
    thread-locals and context variables: through run, a session's turn, and run_async, whose
    caller is the task that awaits it, on its event loop's thread, whatever executor starts the
    run. A tool runs on a thread of its own, so a time limit can leave it behind, and sees the
    caller's context variables."""
    var = contextvars.ContextVar("caller's")
    local = threading.local()
    where: list[tuple[str, int]] = []
    conn_box: dict[str, sqlite3.Connection] = {}

    class Answer(bytes):
        def __bytes__(self) -> bytes:
            where.append(("door __bytes__", threading.get_ident()))
            seen = var.get("none") + ":" + local.__dict__.get("v", "-")
            return b"door:" + seen.encode()

    def host(request: bytes) -> bytes:
        where.append(("door", threading.get_ident()))
        return Answer(b"")

    class Buffered(bytes):
        def __buffer__(self, flags: int) -> memoryview:
            where.append(("read __buffer__", threading.get_ident()))
            return memoryview(b"abc")

    class Provider:
        def stat(self, path: str) -> Stat:
            where.append(("stat", threading.get_ident()))
            return Stat("dir") if path == "/" else Stat("file", size=3)

        def list(self, path: str) -> Any:
            where.append(("list", threading.get_ident()))
            conn_box["conn"].execute("select 1")
            yield ("a", "file")

        def read(self, path: str) -> bytes:
            where.append(("read", threading.get_ident()))
            return Buffered(b"abc")

    class Lookup:
        def __getattr__(self, name: str) -> Any:
            where.append(("getattr " + name, threading.get_ident()))
            return getattr(Provider(), name)

    @tool
    def seen() -> str:
        """What a tool sees of the caller's context."""
        return var.get("none")

    files = "import os\nprint(os.listdir('/m'), os.listdir('/g'))\nprint(open('/m/a').read())\n"
    mounts = [Mount(Provider(), "/m"), Mount(Lookup(), "/g")]
    # A run takes the door or tools, not both, so each is tried beside the mounts in turn.
    shapes = {
        "door": (
            "import _host\nprint(_host.call(b'x').decode())\n" + files,
            b"door:set:here\n['a'] ['a']\nabc\n",
            {"mounts": mounts, "on_host_call": host},
            {"door", "door __bytes__"},
        ),
        "tool": (
            files + "from host import tools\nprint(tools.seen())\n",
            b"['a'] ['a']\nabc\nset\n",
            {"mounts": mounts, "tools": [seen]},
            set(),
        ),
    }
    code, want, options, host_kinds = shapes["door"]

    def prime() -> int:
        """Set the caller's context on this thread, and return the thread."""
        var.set("set")
        local.v = "here"
        conn_box["conn"] = sqlite3.connect(":memory:")
        return threading.get_ident()

    def call(how: str) -> tuple[wasiverse.Completed, int]:
        me = prime()
        try:
            if how == "run":
                return wasiverse.run("python", ["-c", code], **options), me
            with wasiverse.open_session("python", **options) as session:
                return session.run(code), me
        finally:
            conn_box["conn"].close()

    def through_async() -> tuple[wasiverse.Completed, int]:
        async def main() -> tuple[wasiverse.Completed, int]:
            me = prime()
            try:
                done = await wasiverse.run_async("python", ["-c", code], executor=pool, **options)
                return done, me
            finally:
                conn_box["conn"].close()

        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            return asyncio.run(main())

    for shape, how in [(shape, how) for shape in shapes for how in ("run", "session", "run_async")]:
        code, want, options, host_kinds = shapes[shape]
        where.clear()
        with concurrent.futures.ThreadPoolExecutor(1) as worker:
            context = contextvars.copy_context()
            if how == "run_async":
                done, caller = worker.submit(context.run, through_async).result(120)
            else:
                done, caller = worker.submit(context.run, call, how).result(120)
        label = f"{shape} through {how}"
        assert (done.exit_code, done.stdout) == (0, want), (label, done.stderr[-1500:])
        assert done.files is None or done.files.faults == (), (label, done.files)
        kinds = {kind for kind, _ in where}
        assert kinds >= {"stat", "list", "read"} | host_kinds, (label, kinds)
        assert any(kind.startswith("getattr ") for kind in kinds), (label, kinds)
        assert {ident for _, ident in where} == {caller}, (label, where)


# A child that turns on faulthandler, or sets a Python handler for SIGILL, before or after its
# first run, then runs a program that traps by freeing a 200,000-deep list. The engine turns a
# trap into a signal its own handler catches; a handler of the host's put in its place must not
# turn the trap into the host's death or a hang.
FAULTHANDLER_CHILD = r"""
import faulthandler, signal, sys
import wasiverse
order = sys.argv[1]
if order in ("before", "before-then-disable"):
    faulthandler.enable()
warm = wasiverse.run("python", ["-c", "print(1)"])
assert warm.exit_code == 0, warm
if order == "after":
    faulthandler.enable()
elif order == "before-then-disable":
    faulthandler.disable()
elif order == "after-then-disable":
    faulthandler.enable()
    faulthandler.disable()
elif order == "signal-after":
    signal.signal(signal.SIGILL, lambda *a: None)
deep = "x = []\nfor i in range(200000): x = [x]\ndel x"
try:
    if order == "session-turn-after":
        with wasiverse.open_session("python") as session:
            assert session.run("print(1)").exit_code == 0
            faulthandler.enable()
            done = session.run(deep)
    else:
        done = wasiverse.run("python", ["-c", deep])
    print("trapped", done.stopped, flush=True)
except RuntimeError as e:
    print("refused", e, flush=True)
"""


@pytest.mark.parametrize(
    "order",
    [
        "none",
        "before",
        "after",
        "before-then-disable",
        "after-then-disable",
        "signal-after",
        "session-turn-after",
    ],
)
def test_a_faulthandler_change_cannot_kill_the_host(order: str) -> None:
    """Whatever the order of the host's faulthandler (or its own SIGILL handler) and the first
    run, a program that traps leaves the host alive: the trap is returned as "stack overflow",
    or the call is refused with a RuntimeError before the program runs. It never kills the host
    or hangs it. A hung child is failed after a minute."""
    out = run_child(FAULTHANDLER_CHILD, order, timeout=60)
    assert out.returncode == 0, (order, out.returncode, out.stderr[-800:])
    line = out.stdout.strip().splitlines()[-1]
    assert line == "trapped stack overflow" or line.startswith("refused "), line


# A child whose program traps on a path other than a plain call: an async run, an async turn, a
# run on a thread of the host's, and a run whose tool turns faulthandler on between the program's
# start and its trap. The host turns faulthandler on before the first run or after it.
FAULT_PATHS_CHILD = r"""
import asyncio, concurrent.futures, faulthandler, sys
import wasiverse
from wasiverse.tools import tool
path, when = sys.argv[1], sys.argv[2]
if when == "before":
    faulthandler.enable()
warm = wasiverse.run("python", ["-c", "print(1)"])
assert warm.exit_code == 0, warm
if when == "after":
    faulthandler.enable()
deep = "x = []\nfor i in range(200000): x = [x]\ndel x"
@tool
def turn_on() -> str:
    "Turn faulthandler on in the host."
    faulthandler.enable()
    return "on"
def call():
    if path == "async-run":
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            return asyncio.run(wasiverse.run_async("python", ["-c", deep], executor=pool))
    if path == "async-turn":
        async def turn():
            with wasiverse.open_session("python") as session:
                return await session.run_async(deep)
        return asyncio.run(turn())
    if path == "thread":
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            return pool.submit(wasiverse.run, "python", ["-c", deep]).result(120)
    code = "from host import tools\ntools.turn_on()\n" + deep
    return wasiverse.run("python", ["-c", code], tools=[turn_on])
try:
    print("trapped", call().stopped, flush=True)
except RuntimeError as e:
    print("refused", e, flush=True)
"""


@pytest.mark.parametrize(
    ("path", "when"),
    [
        ("async-run", "before"),
        ("async-run", "after"),
        ("async-turn", "before"),
        ("async-turn", "after"),
        ("thread", "before"),
        ("thread", "after"),
        ("tool", "before"),
        ("tool", "during"),
    ],
)
def test_a_fault_handler_cannot_kill_the_host_on_any_path(path: str, when: str) -> None:
    """On every path a program runs by, a host's fault handler installed before the first run
    leaves a trap a trap. One installed later, by the host or by a tool while the program runs,
    leaves the host alive: the trap is returned, or the call is refused with a RuntimeError
    before more of the program runs. A hung child is failed after a minute."""
    out = run_child(FAULT_PATHS_CHILD, path, when, timeout=60)
    assert out.returncode == 0, (path, when, out.returncode, out.stderr[-800:])
    line = out.stdout.strip().splitlines()[-1]
    if when == "before":
        assert line == "trapped stack overflow", line
    else:
        assert line == "trapped stack overflow" or line.startswith("refused "), line


# A child that starts the engine with `wasiverse.catalog()`, which runs no program, and turns
# faulthandler on before that call or after it. Then it runs a program that traps.
ENGINE_START_CHILD = r"""
import faulthandler, sys
import wasiverse
when = sys.argv[1]
if when == "before":
    faulthandler.enable()
wasiverse.catalog()
if when == "after":
    faulthandler.enable()
deep = "x = []\nfor i in range(200000): x = [x]\ndel x"
try:
    print("trapped", wasiverse.run("python", ["-c", deep]).stopped, flush=True)
except RuntimeError as e:
    print("refused", e, flush=True)
"""


@pytest.mark.parametrize("when", ["before", "after"])
def test_the_engine_starts_at_the_first_call_that_reads_the_catalog(when: str) -> None:
    """`wasiverse.catalog()` starts the engine, so a handler installed before it is passed on
    to and a trap stays a trap, and one installed after it refuses the next program, with a
    message that says to install the handler before the engine starts."""
    out = run_child(ENGINE_START_CHILD, when, timeout=60)
    assert out.returncode == 0, (when, out.returncode, out.stderr[-800:])
    line = out.stdout.strip().splitlines()[-1]
    if when == "before":
        assert line == "trapped stack overflow", line
    else:
        assert line.startswith("refused this process's handler for SIG"), line
        assert "Install your handler for" in line, line
        assert "before the engine starts" in line, line
