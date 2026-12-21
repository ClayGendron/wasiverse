"""Calls made side by side each get their own result; a call ends as its caller says, by a
cancel event, a deadline, a cancelled task or Ctrl-C, whether the program computes, sleeps or
waits in the host door; and the process around the calls exits and forks cleanly.

A check whose defect would make a call run for ever, or would end the whole process, runs its
calls in a child process with a fail-safe timeout of 120 s, which is not a timing."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import wasiverse
from wasiverse.tools import tool

from tests._fixtures import (
    TEST_ARTIFACTS_DIR,
    TEST_CACHE_DIR,
    _wasiverse_test_env,
    artifacts_ready,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def _child(script: str, *args: str) -> list[str]:
    """`script` in a fresh Python process that finds the same store and cache; its stdout lines."""
    return _child_process(script, *args).stdout.splitlines()


def _child_process(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    """`script` in a fresh Python process that finds the same store and cache, which exits 0."""
    env = {
        **os.environ,
        "WASIVERSE_STORE": str(TEST_ARTIFACTS_DIR),
        "WASIVERSE_CACHE": str(TEST_CACHE_DIR),
    }
    out = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert out.returncode == 0, (out.returncode, out.stdout[-1500:], out.stderr[-1500:])
    return out


def test_calls_on_one_root_from_four_threads_get_their_own_output(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    done: dict[int, wasiverse.Completed] = {}

    def call(i: int) -> None:
        done[i] = wasiverse.run("python", ["-c", f"print({i})"], root=str(tmp_path))

    threads = [threading.Thread(target=call, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {i: (d.exit_code, d.stdout) for i, d in done.items()} == {
        i: (0, f"{i}\n".encode()) for i in range(4)
    }


MIXED = r"""
import sys, threading
import wasiverse

THREADS, CALLS = 8, int(sys.argv[1])
run = lambda args, **kw: wasiverse.run("python", args, **kw)
run(["-c", "pass"])
wrong, raised = [], []


def one(kind, token):
    want = f"{token}\n".encode()
    if kind == "print":
        r = run(["-c", f"print({token!r})"])
        return r if (r.exit_code, r.stdout) != (0, want) else None
    if kind == "door":
        code = "import _host; print(_host.call(b'x').decode())"
        r = run(["-c", code], on_host_call=lambda frame, t=token: t.encode())
        return r if (r.exit_code, r.stdout) != (0, want) else None
    if kind == "sleep":
        r = run(["-c", f"import time; time.sleep(0.01); print({token!r})"])
        return r if (r.exit_code, r.stdout) != (0, want) else None
    if kind == "fuel":
        r = run(["-c", f"print({token!r})"], max_fuel=10**10)
        return r if (r.exit_code, r.stdout, r.fuel_used is None) != (0, want, False) else None
    # A deadline may end the call before its print; the door, called after the print, says
    # whether the print ran. Nothing but the call's own token is ever allowed.
    printed = []
    code = f"import _host; print({token!r}, flush=True); _host.call(b'x')\nwhile True: pass"
    r = run(["-c", code], on_host_call=lambda frame: printed.append(1) or b"", timeout_s=0.2)
    allowed = {want} if printed else {b"", want}
    return r if r.stopped != "timeout" or r.stdout not in allowed else None


def worker(w):
    for i in range(CALLS):
        kind = ("print", "door", "sleep", "fuel", "deadline")[(w + i) % 5]
        try:
            bad = one(kind, f"t-{w}-{i}")
        except BaseException as e:
            raised.append(f"{kind}: {type(e).__name__}: {e}"[:200])
            continue
        if bad is not None:
            wrong.append(f"{kind}: {bad}"[:300])


sys.setswitchinterval(1e-6)  # frequent thread switches make a race in shared state likely
threads = [threading.Thread(target=worker, args=(w,)) for w in range(THREADS)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print(f"{THREADS * CALLS} calls, {len(wrong)} wrong, {len(raised)} raised")
for line in (raised + wrong)[:5]:
    print(line)
"""


def test_concurrent_calls_of_every_kind_get_their_own_results(artifacts_ready: Path) -> None:
    """Eight threads make 25 calls each, a mix of output, the door, a sleep, a fuel cap and a
    deadline that stops the call: every call gets its own result and nothing raises. In a child
    process, so shared state a race corrupted cannot reach the tests that follow.
    Thirty to forty seconds."""
    lines = _child(MIXED, "25")
    assert lines[:1] == ["200 calls, 0 wrong, 0 raised"], lines


LOOP_FREE = r"""
import asyncio, contextvars, threading
import wasiverse

gate, late = threading.Event(), threading.Event()
request = contextvars.ContextVar("request")


def host(frame):
    # The program waits here until the loop has turned 1,000 times. A blocked loop never turns:
    # the first wait ends at its fail-safe, and every later one at once.
    if request.get(None) != "from main":
        return b"NO CONTEXT"
    if gate.wait(0 if late.is_set() else 60):
        return b"ok"
    late.set()
    return b"LATE"


CODE = "import _host, sys\na = _host.call(b'x')\nprint(sys.argv[1] if a == b'ok' else a.decode())"


async def count():
    for _ in range(1000):
        await asyncio.sleep(0)
    gate.set()


async def main():
    request.set("from main")
    counter = asyncio.create_task(count())
    calls = [wasiverse.run_async("python", ["-c", CODE, f"t{i}"], on_host_call=host)
             for i in range(4)]
    done = await asyncio.gather(*calls)
    await counter
    print(sorted(r.stdout.decode().strip() for r in done))


asyncio.run(main())
"""


def test_async_calls_leave_the_event_loop_free(artifacts_ready: Path) -> None:
    """Four `run_async` calls each wait in the door until the event loop has turned 1,000 times,
    so they finish only if the loop runs while they do; the host function sees the caller's
    context variables."""
    assert _child(LOOP_FREE) == ["['t0', 't1', 't2', 't3']"]


CANCEL_TASK = r"""
import asyncio, concurrent.futures, os, sys, tempfile, threading
tempfile.tempdir = sys.argv[2]
import wasiverse

# The sleeping program computes once it wakes, so only the stop can end it then.
WORK = {"busy": "while True: pass", "sleeping": "import time; time.sleep(10**6)\nwhile True: pass"}[
    sys.argv[1]
]


class Counting(concurrent.futures.ThreadPoolExecutor):
    submitted = finished = 0

    def submit(self, fn, /, *args, **kwargs):
        Counting.submitted += 1

        def counted(*a, **k):
            try:
                return fn(*a, **k)
            finally:
                Counting.finished += 1

        return super().submit(counted, *args, **kwargs)


pool = Counting(1)  # one worker: a new call completes only if the cancelled one freed it
started = threading.Event()


def host(frame):
    started.set()
    return b""


async def main():
    code = "import _host\n_host.call(b'x')\n" + WORK
    call = wasiverse.run_async("python", ["-c", code], on_host_call=host, root=True,
                               timeout_s=None, executor=pool)
    task = asyncio.create_task(call)
    await asyncio.to_thread(started.wait, 120)
    task.cancel()
    try:
        await task
        print("not cancelled")
    except asyncio.CancelledError:
        idle = Counting.finished == Counting.submitted
        print("cancelled", idle, sorted(os.listdir(sys.argv[2])))
    done = await wasiverse.run_async("python", ["-c", "print('next')"], executor=pool)
    print(done.stdout)


asyncio.run(main())
"""


@pytest.mark.parametrize("work", ["busy", "sleeping"])
def test_cancelling_an_async_call_stops_its_program(
    artifacts_ready: Path, tmp_path: Path, work: str
) -> None:
    """Cancelling the task that awaits `run_async` stops its program, computing or asleep, frees
    its worker and removes its private root before `CancelledError` reaches the caller. The
    program has no deadline, so only the cancel can end it."""
    assert _child(CANCEL_TASK, work, str(tmp_path)) == ["cancelled True []", "b'next\\n'"]


DOOR = "import _host\n_host.call(b'x')\n"


@pytest.mark.parametrize("work", ["while True: pass", "import time; time.sleep(10**6)"])
def test_a_cancel_event_stops_a_program_that_computes_or_sleeps(
    artifacts_ready: Path, work: str
) -> None:
    """`run(cancel=event)` stops the program once the event is set, whether it computes or
    sleeps, and names the stop "cancelled", with no exit code and no fuel count."""
    event = threading.Event()

    def sets(frame: bytes) -> bytes:
        event.set()
        return b""

    done = wasiverse.run(
        "python", ["-c", DOOR + work], on_host_call=sets, cancel=event, timeout_s=None
    )
    assert (done.exit_code, done.stopped, done.fuel_used) == (None, "cancelled", None), done


@pytest.mark.parametrize("callback", ["on_host_call", "on_output", "tool"])
def test_a_cancel_set_in_the_callers_own_code_ends_the_run_after_that_call(
    artifacts_ready: Path, callback: str
) -> None:
    """A host function, an output callback, or a tool that sets the run's `cancel` in its third
    call ends the run "cancelled", and wasiverse calls it no more after that call."""
    event = threading.Event()
    calls = [0]

    def counts() -> None:
        calls[0] += 1
        if calls[0] == 3:
            event.set()

    def host(frame: bytes) -> bytes:
        counts()
        return b""

    @tool
    def step() -> int:
        """Count one step."""
        counts()
        return 1

    code, options = {
        "on_host_call": ("import _host\nwhile True: _host.call(b'x')\n", {"on_host_call": host}),
        "on_output": (
            "while True: print('x', flush=True)\n",
            {"on_output": lambda chunk: counts()},
        ),
        "tool": ("from host import tools\nwhile True: tools.step()\n", {"tools": [step]}),
    }[callback]
    done = wasiverse.run(
        "python", ["-c", code], cancel=event, timeout_s=None, max_fuel=10**15, **options
    )
    assert (done.stopped, done.exit_code, calls[0]) == ("cancelled", None, 3), done


def test_a_host_that_raises_cancelled_error_stops_the_call_under_cancel(
    artifacts_ready: Path,
) -> None:
    """A host function that raises `asyncio.CancelledError` stops the call, which raises it to
    the caller, though the program would catch the door's error and compute on with no deadline,
    and though the call has a cancel event of its own."""

    def raises(frame: bytes) -> bytes:
        raise asyncio.CancelledError

    code = (
        "import _host\ntry:\n    _host.call(b'x')\nexcept Exception:\n    pass\nwhile True: pass\n"
    )
    with pytest.raises(asyncio.CancelledError):
        wasiverse.run(
            "python", ["-c", code], on_host_call=raises, cancel=threading.Event(), timeout_s=None
        )


def test_a_deadline_under_a_cancel_event_is_named_a_timeout(artifacts_ready: Path) -> None:
    """With a cancel event that is never set, the deadline still stops a computing program and
    is named "timeout", with no fuel count."""
    done = wasiverse.run(
        "python", ["-c", "while True: pass"], cancel=threading.Event(), timeout_s=0.2
    )
    assert (done.exit_code, done.stopped, done.fuel_used) == (None, "timeout", None), done


AFTER_THE_DOOR = DOOR + "print('after the door')\n"


@pytest.mark.parametrize("size", [2, 0], ids=["an answer", "an empty answer"])
def test_a_cancel_while_the_host_holds_the_door_is_named(artifacts_ready: Path, size: int) -> None:
    """A cancel set while the host function still holds the door, which it keeps for a second
    after, names the run "cancelled", with no exit code, no fuel count and nothing the program
    would print after the door."""
    event = threading.Event()

    def holds(frame: bytes) -> bytes:
        event.set()
        time.sleep(1.0)
        return b"ok"[:size]

    done = wasiverse.run(
        "python", ["-c", AFTER_THE_DOOR], on_host_call=holds, cancel=event, timeout_s=None
    )
    ending = (done.exit_code, done.stopped, done.fuel_used, done.stdout)
    assert ending == (None, "cancelled", None, b""), done


def test_a_deadline_that_passes_while_the_host_holds_the_door_is_named(
    artifacts_ready: Path,
) -> None:
    """A deadline that passes while the host function holds the door names the run "timeout",
    with no exit code, no fuel count and nothing printed after the door. The host notes that the
    program reached the door, so the deadline did not pass before. About 4 s."""
    reached = threading.Event()

    def holds(frame: bytes) -> bytes:
        reached.set()
        time.sleep(3.0)
        return b"ok"

    done = wasiverse.run(
        "python",
        ["-c", AFTER_THE_DOOR],
        on_host_call=holds,
        cancel=threading.Event(),
        timeout_s=2.0,
    )
    assert reached.is_set()
    ending = (done.exit_code, done.stopped, done.fuel_used, done.stdout)
    assert ending == (None, "timeout", None, b""), done


CTRL_C = r"""
import signal, sys, threading, time
signal.signal(signal.SIGINT, signal.default_int_handler)  # as in a plain script
import wasiverse


def host(frame):
    def later():
        time.sleep(0.5)  # a trigger, not a measurement: the program is computing or asleep by then
        signal.raise_signal(signal.SIGINT)

    threading.Thread(target=later, daemon=True).start()
    return b"ok"


work = "x = 0\nfor i in range(30_000_000):\n    x += i\n" if sys.argv[1] == "computes" else ""
sleep = "import time\ntime.sleep(10**6)\nprint('woke')\n"
code = "import _host\n_host.call(b'go')\n" + work + sleep
try:
    done = wasiverse.run("python", ["-c", code], on_host_call=host, timeout_s=None)
    print("returned", done.exit_code, done.stopped, done.stdout)
except KeyboardInterrupt:
    print("KeyboardInterrupt")
print("next", wasiverse.run("python", ["-c", "print(1)"]).stdout)
"""


@pytest.mark.parametrize("when", ["computes", "waits"])
def test_ctrl_c_while_the_program_runs_ends_the_call(artifacts_ready: Path, when: str) -> None:
    """Ctrl-C on the main thread while the program computes or sleeps raises
    `KeyboardInterrupt` from `run`, and the process goes on to make another call."""
    assert _child(CTRL_C, when) == ["KeyboardInterrupt", "next b'1\\n'"]


CTRL_C_AND_CANCEL = r"""
import signal, threading, time
signal.signal(signal.SIGINT, signal.default_int_handler)
import wasiverse

event = threading.Event()


def holds(frame):
    signal.raise_signal(signal.SIGINT)
    event.set()
    time.sleep(1.0)
    return b"ok"


code = "import _host\n_host.call(b'x')\nprint('after the door')\n"
try:
    r = wasiverse.run("python", ["-c", code], on_host_call=holds, cancel=event, timeout_s=None)
    print("returned", r.stopped)
except KeyboardInterrupt:
    print("KeyboardInterrupt")
"""


def test_ctrl_c_comes_before_a_cancel_both_pending_in_the_door(artifacts_ready: Path) -> None:
    """Ctrl-C and a cancel both pending while the host holds the door: the call raises
    `KeyboardInterrupt`."""
    assert _child(CTRL_C_AND_CANCEL) == ["KeyboardInterrupt"]


AT_EXIT = r"""
import asyncio, threading
import wasiverse

started = threading.Event()


def host(frame):
    started.set()
    return b""


loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
code = "import _host\n_host.call(b'x')\nwhile True: pass"
for _ in range(2):
    call = wasiverse.run_async("python", ["-c", code], on_host_call=host, timeout_s=None)
    asyncio.run_coroutine_threadsafe(call, loop)
started.wait(120)
print("exiting")
"""


def test_the_process_exits_while_async_programs_run(artifacts_ready: Path) -> None:
    """At interpreter exit the programs `run_async` started on its own workers, with no
    deadline, are stopped, so the process exits."""
    assert _child(AT_EXIT) == ["exiting"]


AT_EXIT_IN_A_SESSION = r"""
import asyncio, threading
import wasiverse

started = threading.Event()


def host(frame):
    started.set()
    return b""


loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
session = wasiverse.open_session("python", on_host_call=host)
turn = session.run_async("import _host\n_host.call(b'x')\nwhile True: pass", timeout_s=None)
asyncio.run_coroutine_threadsafe(turn, loop)
started.wait(120)
print("exiting")
"""


def test_the_process_exits_while_an_async_session_turn_runs(artifacts_ready: Path) -> None:
    """At interpreter exit a session's async turn, with no deadline, is stopped, so the process
    exits."""
    assert _child(AT_EXIT_IN_A_SESSION) == ["exiting"]


AT_EXIT_FROM_THE_MAIN_LOOP = r"""
import asyncio, sys, threading
import wasiverse

started = threading.Event()


def host(frame):
    started.set()
    return b""


code = "import _host\n_host.call(b'x')\nwhile True: pass"
loop = asyncio.new_event_loop()
if sys.argv[1] == "run":
    call = wasiverse.run_async("python", ["-c", code], on_host_call=host, timeout_s=None)
else:
    session = wasiverse.open_session("python", on_host_call=host)
    call = session.run_async(code, timeout_s=None)
loop.create_task(call)


async def wait():
    while not started.is_set():
        await asyncio.sleep(0.05)


loop.run_until_complete(wait())
print("exiting")
"""


@pytest.mark.parametrize("call", ["run", "session"])
def test_the_process_exits_quietly_with_a_call_left_on_the_main_loop(
    artifacts_ready: Path, call: str
) -> None:
    """A call left pending on a loop the main thread ran is stopped at exit, and wasiverse
    prints nothing as Python lets the call go."""
    out = _child_process(AT_EXIT_FROM_THE_MAIN_LOOP, call)
    assert out.stdout.splitlines() == ["exiting"]
    assert "Traceback" not in out.stderr, out.stderr
    assert "Exception ignored" not in out.stderr, out.stderr


AT_EXIT_FROM_A_THREAD_PYTHON_WAITS_FOR = r"""
import asyncio, threading
import wasiverse

started = threading.Event()


def host(frame):
    started.set()
    return b""


code = "import _host\n_host.call(b'x')\nwhile True: pass"


async def main():
    r = await wasiverse.run_async("python", ["-c", code], on_host_call=host, timeout_s=None)
    print(r.stopped, flush=True)


threading.Thread(target=asyncio.run, args=(main(),)).start()
started.wait(120)
print("exiting", flush=True)
"""


def test_an_async_call_on_a_thread_of_the_callers_is_stopped_as_the_main_thread_ends(
    artifacts_ready: Path,
) -> None:
    """The main thread ends while a thread that is no daemon awaits a call. Python shuts its
    executors down then, so the call could not take its next step: it is stopped like the
    others, its thread is told so, and the process exits."""
    assert _child(AT_EXIT_FROM_A_THREAD_PYTHON_WAITS_FOR) == ["exiting", "cancelled"]


AT_EXIT_WHILE_OUTPUT_STREAMS = r"""
import asyncio, threading
import wasiverse

started = threading.Event()


def seen(chunk):
    started.set()


async def main():
    try:
        r = await wasiverse.run_async(
            "python", ["-u", "-c", "while True: print('x' * 64)"],
            on_output=seen, timeout_s=None, max_output_bytes=None,
        )
        print(r.stopped, flush=True)
    except BaseException as e:
        print(type(e).__name__, e, flush=True)


threading.Thread(target=asyncio.run, args=(main(),)).start()
started.wait(120)
print("exiting", flush=True)
"""


def test_a_streaming_call_stopped_as_the_main_thread_ends_is_told_it_was_cancelled(
    artifacts_ready: Path,
) -> None:
    """A step may hand back output it had queued before it saw the stop, and Python's
    executors take no more work by then. The call still ends as cancelled, every time."""
    for _ in range(8):
        assert _child(AT_EXIT_WHILE_OUTPUT_STREAMS) == ["exiting", "cancelled"]


IMPORTED_AT_EXIT = r"""
import atexit, threading


def late():
    import wasiverse

    done = wasiverse.run("python", ["-c", "print(6 * 7)"])
    print(done.stdout.decode().strip(), flush=True)


atexit.register(late)
"""


def test_a_first_import_while_the_process_exits_still_runs_a_program(
    artifacts_ready: Path,
) -> None:
    """A process may import wasiverse for the first time in an exit handler, after Python has
    stopped taking hooks for the main thread's end. The import and a run both work."""
    assert _child(IMPORTED_AT_EXIT) == ["42"]


FORK = r"""
import os, sys
import wasiverse

if sys.argv[1] == "used":
    wasiverse.run("python", ["-c", "pass"])
pid = os.fork()
if pid == 0:
    try:
        r = wasiverse.run("python", ["-c", "print('ran')"])
        print("child", r.stdout.decode().strip(), flush=True)
    except RuntimeError as e:
        print("child refused" if "fork" in str(e) else f"child {e}", flush=True)
    os._exit(0)
_, status = os.waitpid(pid, 0)
print("status", os.waitstatus_to_exitcode(status))
print("parent", wasiverse.run("python", ["-c", "print('again')"]).stdout.decode().strip())
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="this system has no fork")
@pytest.mark.parametrize(
    ("parent", "child"), [("used", "child refused"), ("imported", "child ran")]
)
def test_a_child_forked_after_a_run_is_refused(
    artifacts_ready: Path, parent: str, child: str
) -> None:
    """A child forked after its parent ran a program is refused with an error that names the
    fork, and the parent runs on; a child of a parent that only imported wasiverse runs."""
    assert _child(FORK, parent) == [child, "status 0", "parent again"]


FORK_AND_EXIT = r"""
import os, sys
import wasiverse

first = wasiverse.run("python", ["-c", "print(1)"]).stdout
pid = os.fork()
if pid == 0:
    sys.exit(0)  # the child's exit runs every clean-up handler the parent registered
os.waitpid(pid, 0)
print(first, wasiverse.run("python", ["-c", "import json; print(2)"]).stdout)
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="this system has no fork")
def test_a_forked_child_that_exits_leaves_its_parent_running(artifacts_ready: Path) -> None:
    """A child forked after a call that exits through Python's own clean-up removes nothing its
    parent still needs: the parent's next call imports from the library as before."""
    assert _child(FORK_AND_EXIT) == ["b'1\\n' b'2\\n'"]


_EXIT_ROUNDS = 30

AT_EXIT_DAEMON_RUN = r"""
import threading
import wasiverse

started = threading.Event()


def seen(chunk):
    started.set()


def work():
    try:
        wasiverse.run(
            "python",
            ["-u", "-c", "while True: print('x' * 64)"],
            on_output=seen,
            timeout_s=None,
            max_output_bytes=None,
        )
    except Exception:
        pass


threading.Thread(target=work, daemon=True).start()
started.wait(120)
print("exiting", flush=True)
"""

AT_EXIT_DAEMON_RUN_ASYNC = r"""
import asyncio, threading
import wasiverse

started = threading.Event()


def seen(chunk):
    started.set()


loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
for _ in range(2):
    call = wasiverse.run_async(
        "python",
        ["-u", "-c", "while True: print('x' * 64)"],
        on_output=seen,
        timeout_s=None,
        max_output_bytes=None,
    )
    asyncio.run_coroutine_threadsafe(call, loop)
started.wait(120)
print("exiting", flush=True)
"""

AT_EXIT_DAEMON_SESSION = r"""
import threading
import wasiverse

started = threading.Event()


def work():
    try:
        while True:
            s = wasiverse.open_session("python")
            started.set()
            s.run("x = 1")
            s.close()
    except Exception:
        pass


for _ in range(2):
    threading.Thread(target=work, daemon=True).start()
started.wait(120)
print("exiting", flush=True)
"""

AT_EXIT_DAEMON_TOOL_CALLBACK = r"""
import threading
import wasiverse
from wasiverse.tools import tool

started = threading.Event()


def seen(chunk):
    started.set()


@tool
def nested() -> int:
    "Run a nested program while the process exits."
    wasiverse.run(
        "python",
        ["-u", "-c", "while True: print('x' * 64)"],
        on_output=seen,
        timeout_s=None,
        max_output_bytes=None,
    )
    return 1


def work():
    try:
        wasiverse.run(
            "python",
            ["-c", "from host import tools\ntools.nested()\n"],
            tools=[nested],
            timeout_s=None,
        )
    except Exception:
        pass


threading.Thread(target=work, daemon=True).start()
started.wait(120)
print("exiting", flush=True)
"""

_DAEMON_EXIT_SCRIPTS = {
    "run": AT_EXIT_DAEMON_RUN,
    "run_async": AT_EXIT_DAEMON_RUN_ASYNC,
    "session": AT_EXIT_DAEMON_SESSION,
    "tool_callback": AT_EXIT_DAEMON_TOOL_CALLBACK,
}


@pytest.mark.parametrize("kind", ["run", "run_async", "session", "tool_callback"])
def test_the_process_exits_cleanly_while_a_daemon_thread_runs(
    artifacts_ready: Path, kind: str
) -> None:
    """Exiting while a daemon thread is inside `run`, `run_async`, a `Session`, or a nested call
    inside a tool callback stops the in-flight calls and exits 0 across a bounded number of
    rounds."""
    script = _DAEMON_EXIT_SCRIPTS[kind]
    for _ in range(_EXIT_ROUNDS):
        assert _child(script) == ["exiting"]


AT_EXIT_DAEMON_MOUNTED_SESSION = r"""
import threading, time
import wasiverse
from wasiverse import Errno, Mount, Stat

started = threading.Event()


class SlowMount:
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
        for _ in range(100):
            time.sleep(0.0005)
        self.files[path] = bytes(data)

    def mkdir(self, path):
        return Errno.EPERM

    def remove(self, path):
        self.files.pop(path, None)

    def rmdir(self, path):
        return Errno.EPERM

    def rename(self, src, dst):
        self.files[dst] = self.files.pop(src)


SETUP = (
    "import atexit\n"
    "def h():\n"
    "    open('/m/a.txt', 'w').write('x')\n"
    "atexit.register(h)\n"
)


def work():
    s = wasiverse.open_session("python", mounts=[Mount(SlowMount(), "/m", writable=True)])
    s.run(SETUP)
    started.set()
    try:
        while True:
            time.sleep(0.001)
            s.ended_reason
    except Exception:
        pass
    del s


for _ in range(2):
    threading.Thread(target=work, daemon=True).start()
started.wait(120)
print("exiting", flush=True)
"""


def test_the_process_exits_cleanly_while_a_daemon_session_with_a_mount_is_dropped(
    artifacts_ready: Path,
) -> None:
    """Dropping an open `Session` with a Python-served mount on a daemon thread during shutdown
    does not run `Session::drop` callbacks on that daemon thread."""
    for _ in range(5):
        assert _child(AT_EXIT_DAEMON_MOUNTED_SESSION) == ["exiting"]


AT_EXIT_DAEMON_MAKE_SNAPSHOT = r"""
import sys, threading, time
import wasiverse

started = threading.Event()
mode = sys.argv[1]


def host(frame):
    started.set()
    for _ in range(20):
        time.sleep(0.0005)
    return b"ok"


def work():
    try:
        if mode == "busy":
            code = "import _host\n_host.call(b'x')\nwhile True: pass\n"
        else:
            code = "import _host\nwhile True:\n    _host.call(b'x')\n"
        wasiverse.make_snapshot("python", code, on_host_call=host, timeout_s=None)
    except Exception:
        pass


threading.Thread(target=work, daemon=True).start()
started.wait(120)
print("exiting", flush=True)
"""


@pytest.mark.parametrize("mode", ["busy", "host_loop"])
def test_the_process_exits_cleanly_while_a_daemon_thread_makes_a_snapshot(
    artifacts_ready: Path, mode: str
) -> None:
    """Exiting while a daemon thread is inside `make_snapshot` with no timeout cancels the
    snapshot's code and returns quickly without aborting."""
    for _ in range(5):
        t0 = time.monotonic()
        assert _child(AT_EXIT_DAEMON_MAKE_SNAPSHOT, mode) == ["exiting"]
        assert time.monotonic() - t0 < 8.0


AT_EXIT_DAEMON_SESSION_RUN_AND_CLOSE = r"""
import threading
import wasiverse

started = threading.Event()
sessions = [wasiverse.open_session("python") for _ in range(3)]


def runner(s):
    def seen(chunk):
        started.set()

    try:
        s.run(
            "while True: print('x' * 64, flush=True)",
            on_output=seen,
            timeout_s=None,
            max_output_bytes=None,
        )
    except Exception:
        pass


def closer(s):
    started.wait(120)
    try:
        s.close()
    except Exception:
        pass


for s in sessions:
    threading.Thread(target=runner, args=(s,), daemon=True).start()
    threading.Thread(target=closer, args=(s,), daemon=True).start()

started.wait(120)
print("exiting", flush=True)
"""


def test_the_process_exits_cleanly_while_daemon_threads_run_and_close_a_session(
    artifacts_ready: Path,
) -> None:
    """When one daemon thread steps a session turn and another waits inside `Session.close()`,
    exit ends the parked turn and drains both threads without deadlocking."""
    for _ in range(5):
        t0 = time.monotonic()
        assert _child(AT_EXIT_DAEMON_SESSION_RUN_AND_CLOSE) == ["exiting"]
        assert time.monotonic() - t0 < 10.0


AT_EXIT_WHILE_HOST_CALLS_LOOP = r"""
import asyncio, threading
import wasiverse

started = threading.Event()


def host(frame):
    started.set()
    return b"ok"


async def main():
    try:
        r = await wasiverse.run_async(
            "python",
            ["-c", "import _host\nwhile True:\n    _host.call(b'x')\n"],
            on_host_call=host,
            timeout_s=None,
        )
        print(r.stopped, flush=True)
    except BaseException as e:
        print(type(e).__name__, e, flush=True)


threading.Thread(target=asyncio.run, args=(main(),)).start()
started.wait(120)
print("exiting", flush=True)
"""


def test_a_host_call_run_stopped_as_the_main_thread_ends_is_told_it_was_cancelled(
    artifacts_ready: Path,
) -> None:
    """A non-daemon async call looping on host calls finishes as `cancelled` when the main thread
    ends, even when the step in flight returns a host-call event after closing begins."""
    for _ in range(8):
        assert _child(AT_EXIT_WHILE_HOST_CALLS_LOOP) == ["exiting", "cancelled"]


AT_EXIT_MID_HOST_CALLBACK = r"""
import asyncio, threading, time
import wasiverse

entered = threading.Event()


def slow_host(frame):
    entered.set()
    time.sleep(0.15)
    return b"ok"


async def main():
    try:
        r = await wasiverse.run_async(
            "python",
            ["-c", "import _host\nwhile True:\n    _host.call(b'x')\n"],
            on_host_call=slow_host,
            timeout_s=None,
        )
        print(r.stopped, flush=True)
    except BaseException as e:
        print(type(e).__name__, e, flush=True)


threading.Thread(target=asyncio.run, args=(main(),)).start()
entered.wait(120)
print("exiting", flush=True)
"""


def test_a_host_call_run_stopped_mid_callback_as_the_main_thread_ends_is_told_it_was_cancelled(
    artifacts_ready: Path,
) -> None:
    """A non-daemon async call still finishes as `cancelled` when closing starts while
    `on_host_call` is running."""
    for _ in range(5):
        assert _child(AT_EXIT_MID_HOST_CALLBACK) == ["exiting", "cancelled"]


AT_EXIT_MOUNTED_SESSION_NO_CONCURRENT_CALL = r"""
import threading, time
import wasiverse
from wasiverse._process import process

in_write = threading.Event()
in_blocker = threading.Event()
lock = threading.Lock()
active = 0
concurrent = 0


class CheckMount:
    def open(self, path, **kw):
        if path in ("", "/"):
            return (1, wasiverse.Stat("dir", 0))
        return (2, wasiverse.Stat("file", 0))

    def read_at(self, handle, offset, max_bytes):
        return b""

    def write(self, handle, data, *, offset=None, append=False):
        global active, concurrent
        with lock:
            active += 1
            if active > 1:
                concurrent += 1
        in_write.set()
        try:
            time.sleep(0.25)
            return len(data)
        finally:
            with lock:
                active -= 1

    def set_size(self, handle, size):
        return None

    def set_flags(self, handle, *, append=False, nonblock=False):
        return None

    def stat_handle(self, handle):
        return wasiverse.Stat("dir" if handle == 1 else "file", 0)

    def sync(self, handle, *, data_only=False):
        return None

    def close(self, handle, *, commit=True):
        global active, concurrent
        with lock:
            active += 1
            if active > 1:
                concurrent += 1
        try:
            return None
        finally:
            with lock:
                active -= 1

    def readdir_page(self, handle, cursor=None, max_entries=256):
        return ([], None)

    def stat_path(self, path, *, follow_symlinks=True):
        if path in ("", "/"):
            return wasiverse.Stat("dir", 0)
        return wasiverse.Errno.ENOENT

    def mkdir(self, path):
        return None

    def remove(self, path):
        return None

    def rmdir(self, path):
        return None

    def rename(self, old_path, new_path):
        return None


s = wasiverse.open_session(
    "python",
    mounts=[wasiverse.Mount(CheckMount(), "/m", writable=True)],
)


def sess_worker():
    try:
        s.run("f = open('/m/x', 'wb'); f.write(b'hello'); f.flush()", timeout_s=None)
    except Exception:
        pass


def blocker():
    with process().native_call():
        in_blocker.set()
        time.sleep(0.15)


threading.Thread(target=sess_worker, daemon=True).start()
threading.Thread(target=blocker, daemon=True).start()
in_write.wait(120)
in_blocker.wait(120)
print(f"before={concurrent}", flush=True)
process().stop_stepping_runs()
process().shutdown_all()
print(f"after={concurrent}", flush=True)
"""


def test_exit_drain_does_not_call_a_sessions_mount_from_two_threads(
    artifacts_ready: Path,
) -> None:
    """Exit draining never calls `leave()` on a session whose thread is still inside a mount
    callback, so the mount provider is never entered from two threads at once."""
    assert _child(AT_EXIT_MOUNTED_SESSION_NO_CONCURRENT_CALL) == ["before=0", "after=0"]


AT_EXIT_STUCK_SESSION_CLOSE = r"""
import threading, time
import wasiverse
from wasiverse._process import process

state = process()
state._drain_timeout_s = 0.05

s = wasiverse.open_session("python", shutdown_timeout_s=3.0)
s.run("import atexit\natexit.register(lambda: [None for _ in iter(int, 1)])\n")

closing = threading.Event()


def closer():
    closing.set()
    try:
        s.close()
    except Exception:
        pass


threading.Thread(target=closer, daemon=True).start()
closing.wait(120)
# Wait until the daemon thread is inside native `Session.close()`.
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    with state.lock:
        if state._in_native > 0:
            break
    time.sleep(0.005)
print("exiting", flush=True)
"""


def test_shutdown_all_does_not_block_on_a_stuck_session_close(
    artifacts_ready: Path,
) -> None:
    """When a daemon thread is stuck inside `Session.close()`, `shutdown_all()` skips closing that
    session again rather than blocking past `_drain_timeout_s` in `wait_ended`."""
    t0 = time.monotonic()
    assert _child(AT_EXIT_STUCK_SESSION_CLOSE) == ["exiting"]
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0, f"shutdown_all blocked on stuck Session.close(): {elapsed:.2f}s"


AT_EXIT_CALLBACK_BENEATH_NATIVE = r"""
import threading, time
import wasiverse

started = threading.Event()


def host(frame):
    started.set()
    for _ in range(200):
        time.sleep(0.0005)
    return b"ok"


def work():
    try:
        wasiverse.make_snapshot(
            "python",
            "import _host\n_host.call(b'x')\n",
            on_host_call=host,
            timeout_s=None,
        )
    except Exception:
        pass


for _ in range(2):
    threading.Thread(target=work, daemon=True).start()
started.wait(120)
print("exiting", flush=True)
"""


def test_the_process_exits_cleanly_while_a_callback_runs_beneath_native(
    artifacts_ready: Path,
) -> None:
    """A callback invoked from native code keeps that thread counted as inside native, so exit
    waits for the callback and native frame beneath it to return before interpreter shutdown."""
    for _ in range(5):
        assert _child(AT_EXIT_CALLBACK_BENEATH_NATIVE) == ["exiting"]


AT_EXIT_FALLBACK = r"""
import threading

# Remove threading._register_atexit before wasiverse is imported so atexit acts as the fallback.
if hasattr(threading, "_register_atexit"):
    delattr(threading, "_register_atexit")

import wasiverse

started = threading.Event()


def seen(chunk):
    started.set()


def work():
    try:
        wasiverse.run(
            "python",
            ["-u", "-c", "while True: print('x' * 64)"],
            on_output=seen,
            timeout_s=None,
            max_output_bytes=None,
        )
    except Exception:
        pass


threading.Thread(target=work, daemon=True).start()
started.wait(120)
print("exiting", flush=True)
"""


def test_atexit_fallback_drains_daemon_calls_without_threading_hook(
    artifacts_ready: Path,
) -> None:
    """When `threading._register_atexit` is absent, the `atexit` hook sets closing, cancels
    in-flight calls, drains native frames, and exits 0 cleanly."""
    for _ in range(5):
        assert _child(AT_EXIT_FALLBACK) == ["exiting"]


GATE_AFTER_EXIT = r"""
import asyncio, tempfile
from pathlib import Path
import wasiverse
from wasiverse._process import process

wasiverse.run("python", ["-c", "pass"])
sess = wasiverse.open_session("python")
snap = wasiverse.make_snapshot("python", "x = 1")
tmp = Path(tempfile.mkdtemp(prefix="wasiverse-gate-"))
snap_file = tmp / "s.snap"
snap.save(snap_file)
wasm = b"\x00asm\x01\x00\x00\x00"

state = process()
state.stop_stepping_runs()

checks = [
    ("stats", lambda: wasiverse.stats()),
    ("catalog", lambda: wasiverse.catalog()),
    ("manual", lambda: wasiverse.manual("python")),
    ("packages", lambda: wasiverse.packages("python")),
    ("download", lambda: wasiverse.download("python", from_dir=tmp)),
    ("run", lambda: wasiverse.run("python", ["-c", "pass"])),
    ("run_async", lambda: asyncio.run(wasiverse.run_async("python", ["-c", "pass"]))),
    ("run_wasm", lambda: wasiverse.run_wasm(wasm)),
    ("run_wasm_async", lambda: asyncio.run(wasiverse.run_wasm_async(wasm))),
    ("open_session", lambda: wasiverse.open_session("python")),
    ("make_snapshot", lambda: wasiverse.make_snapshot("python", "y = 2")),
    ("determinism", lambda: wasiverse.Determinism.deterministic(b"\0" * 32)),
    ("memory_source", lambda: wasiverse.MemorySource({"a.txt": b"1"})),
    ("snapshot_check", lambda: snap.check()),
    ("snapshot_save", lambda: snap.save(tmp / "s2.snap")),
    ("snapshot_load", lambda: wasiverse.Snapshot.load(snap_file)),
    ("session_run", lambda: sess.run("pass")),
    ("session_run_async", lambda: asyncio.run(sess.run_async("pass"))),
    ("session_snapshot", lambda: sess.snapshot()),
    ("session_ended_reason", lambda: sess.ended_reason),
    ("session_shutdown_outcome", lambda: sess.shutdown_outcome),
    ("session_close", lambda: sess.close()),
]

failed = []
for name, fn in checks:
    try:
        fn()
    except RuntimeError as exc:
        if "shutting down" not in str(exc):
            failed.append(f"{name}: wrong error {exc!r}")
    else:
        failed.append(f"{name}: did not raise")

print("ok" if not failed else "\n".join(failed))
"""


def test_native_entries_raise_once_closing_is_set(artifacts_ready: Path) -> None:
    """Once the exit hook sets the closing flag, every entry into the native module raises
    before calling in."""
    assert _child(GATE_AFTER_EXIT) == ["ok"]


def test_exit_drain_waits_for_compile_and_bounds_stuck_calls() -> None:
    """The exit drain waits for an active compile and for cancelled calls to leave native, and
    returns once its finite bound expires without waiting twice across both hooks."""
    from wasiverse._process import _Process

    # A compile cannot be cancelled; the exit hook waits until it finishes.
    state = _Process()
    state._drain_timeout_s = 0.05
    state._compile_drain_timeout_s = 5.0
    in_compile = threading.Event()
    release_compile = threading.Event()

    def compiler() -> None:
        with state.native_call(compiling=True):
            in_compile.set()
            release_compile.wait(5.0)

    t = threading.Thread(target=compiler, daemon=True)
    t.start()
    assert in_compile.wait(5.0)

    def release_soon() -> None:
        time.sleep(0.15)
        release_compile.set()

    threading.Thread(target=release_soon, daemon=True).start()
    t0 = time.monotonic()
    state.stop_stepping_runs()
    elapsed = time.monotonic() - t0
    t.join(5.0)
    assert elapsed >= 0.12, f"did not wait for compile: {elapsed:.3f}s"

    # Once `mark_compile_done()` runs, a stuck thread uses the shorter drain bound, not the
    # compile bound, and `shutdown_all()` does not repeat an already-expired wait.
    switched = _Process()
    switched._drain_timeout_s = 0.05
    switched._compile_drain_timeout_s = 5.0
    in_switched = threading.Event()
    never_switched = threading.Event()

    def compile_then_callback() -> None:
        with switched.native_call(compiling=True):
            switched.mark_compile_done()
            in_switched.set()
            never_switched.wait(5.0)

    t_sw = threading.Thread(target=compile_then_callback, daemon=True)
    t_sw.start()
    assert in_switched.wait(5.0)
    try:
        t0 = time.monotonic()
        switched.stop_stepping_runs()
        first_wait = time.monotonic() - t0
        assert 0.03 <= first_wait < 1.0, f"drain bound after compile failed: {first_wait:.3f}s"
        t1 = time.monotonic()
        switched.shutdown_all()
        second_wait = time.monotonic() - t1
        assert second_wait < 0.03, f"shutdown_all waited a second time: {second_wait:.3f}s"
    finally:
        never_switched.set()
        t_sw.join(5.0)

    # A stuck non-compile native call never hangs process exit past its finite bound.
    stuck = _Process()
    stuck._drain_timeout_s = 0.05
    stuck._compile_drain_timeout_s = 5.0
    in_call = threading.Event()
    never = threading.Event()

    def waiter() -> None:
        with stuck.native_call():
            in_call.set()
            never.wait(5.0)

    t2 = threading.Thread(target=waiter, daemon=True)
    t2.start()
    assert in_call.wait(5.0)
    try:
        t0 = time.monotonic()
        stuck.stop_stepping_runs()
        elapsed = time.monotonic() - t0
        assert 0.03 <= elapsed < 1.0, f"drain bound was not honored: {elapsed:.3f}s"
    finally:
        never.set()
        t2.join(5.0)

    # A stuck compile also ends at its finite compile bound and never hangs forever.
    stuck_compile = _Process()
    stuck_compile._drain_timeout_s = 0.05
    stuck_compile._compile_drain_timeout_s = 0.05
    in_stuck_compile = threading.Event()
    never_compile = threading.Event()

    def stuck_compiler() -> None:
        with stuck_compile.native_call(compiling=True):
            in_stuck_compile.set()
            never_compile.wait(5.0)

    t3 = threading.Thread(target=stuck_compiler, daemon=True)
    t3.start()
    assert in_stuck_compile.wait(5.0)
    try:
        t0 = time.monotonic()
        stuck_compile.stop_stepping_runs()
        elapsed = time.monotonic() - t0
        assert 0.03 <= elapsed < 1.0, f"compile drain bound was not honored: {elapsed:.3f}s"
    finally:
        never_compile.set()
        t3.join(5.0)
