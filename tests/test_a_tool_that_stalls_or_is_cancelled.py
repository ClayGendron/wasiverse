"""A tool that takes too long, or whose run is cancelled or interrupted: the program's call is
answered and the run goes on or ends by name, a tool left running is bounded and counted, and a
gate still deciding when its call ends lets no tool run. A tool that must block waits on an
event the check sets; a short `timeout_s` only chooses the outcome."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import ctypes
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
import wasiverse
from wasiverse.tools import ToolCall, tool

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._tool_threads import SIX_CALLS, tool_threads_running, until_tool_threads_are

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# A wait no working run comes near: a check that reaches it fails by name.
BACKSTOP_S = 60.0


@pytest.fixture
def release() -> Iterator[threading.Event]:
    """An event the check's blocking tools wait on, set at the end, so no check leaves a tool
    thread for the next one to count."""
    event = threading.Event()
    yield event
    event.set()


LATE = """
from host import tools
try:
    tools.a()
except TimeoutError as e:
    print(type(e).__name__, e)
print(tools.b())
"""


def test_a_tool_timeout_ends_the_call_not_the_run(
    artifacts_ready: Path, release: threading.Event
) -> None:
    """A times out and the program runs on. B lets A go and waits until A has returned, so A's
    late result arrives while B's call is in flight; the program gets B's answer, never A's."""
    threads: list[threading.Thread] = []

    @tool(timeout_s=0.05)
    def a() -> str:
        """Wait for the check."""
        threads.append(threading.current_thread())
        release.wait(BACKSTOP_S)
        return "A's late result"

    @tool
    def b() -> str:
        """Let A go, wait for its late result, then answer."""
        release.set()
        for t in threads:
            t.join(BACKSTOP_S)
        return "B's answer"

    done = wasiverse.run("python", ["-c", LATE], tools=[a, b])
    assert done.stdout == b"ToolTimeout a timed out after 0.05 s\nB's answer\n", done
    assert done.tools is not None
    assert [(o.tool, o.outcome, o.abandoned) for o in done.tools.outcomes[1:]] == [
        ("a", "timeout", True),
        ("b", "ok", False),
    ]
    assert len(threads) == 1 and not threads[0].is_alive()


SEEN = contextvars.ContextVar("SEEN", default=False)

IN_TURN = """
from host import tools
for name in ("first", "second", "slow", "third"):
    try:
        getattr(tools, name)()
    except TimeoutError:
        pass
"""


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_runs_calls_share_a_thread_until_one_is_left_running(
    artifacts_ready: Path, release: threading.Event, asynchronous: bool
) -> None:
    """A run's calls follow one another on one thread, each in its own copy of the caller's
    context. A call the run stops waiting for keeps the thread, the next call gets another, and
    each thread ends with its last call or with the run."""
    threads: list[threading.Thread] = []
    seen: list[bool] = []

    def look() -> None:
        threads.append(threading.current_thread())
        seen.append(SEEN.get())
        SEEN.set(True)

    def slow() -> None:
        look()
        release.wait(BACKSTOP_S)

    tools = [
        tool(look, name="first", description="Look."),
        tool(look, name="second", description="Look."),
        tool(slow, name="slow", description="Stall.", timeout_s=0.05),
        tool(look, name="third", description="Look."),
    ]
    if asynchronous:
        done = asyncio.run(wasiverse.run_async("python", ["-c", IN_TURN], tools=tools))
    else:
        done = wasiverse.run("python", ["-c", IN_TURN], tools=tools)
    assert done.exit_code == 0, done
    first, second, stalled, third = threads
    assert first is second is stalled is not third
    assert seen == [False] * 4
    third.join(BACKSTOP_S)
    assert not third.is_alive() and stalled.is_alive()
    release.set()
    stalled.join(BACKSTOP_S)
    assert not stalled.is_alive()


class Late(Exception):
    """What a helper raises in a thread whose tool took too long."""


def test_an_exception_that_comes_after_its_tool_returned_costs_no_later_call(
    artifacts_ready: Path,
) -> None:
    """A helper that ends a slow tool raises an exception in the tool's thread, and can be late.
    The run's next call is on that thread, and is answered all the same."""
    helpers: list[threading.Timer] = []

    @tool
    def first() -> int:
        """Return before the helper acts."""
        thread = ctypes.c_ulong(threading.get_ident())
        late = threading.Timer(
            0.05, ctypes.pythonapi.PyThreadState_SetAsyncExc, (thread, ctypes.py_object(Late))
        )
        helpers.append(late)
        late.start()
        return 1

    @tool
    def second() -> int:
        """Wait for the helper, and return."""
        return 2

    code = (
        "import time\nfrom host import tools\n"
        "print(tools.first())\ntime.sleep(0.3)\nprint(tools.second())"
    )
    done = wasiverse.run("python", ["-c", code], tools=[first, second], timeout_s=20)
    assert (done.exit_code, done.stdout) == (0, b"1\n2\n"), done
    assert not helpers[0].is_alive()


def test_a_tool_blocking_past_the_runs_deadline_is_answered(
    artifacts_ready: Path, release: threading.Event
) -> None:
    """A tool with no timeout of its own blocks past the run's 3 s limit: the program's call
    is answered `timeout` before the limit, so `run` returns while the tool still blocks. The
    program ends by itself in the time left, or the limit stops it. Takes about 4 s."""

    @tool
    def block() -> int:
        """Wait for the check, which lets go only after run returns."""
        release.wait(BACKSTOP_S)
        return 1

    done = wasiverse.run(
        "python", ["-c", "from host import tools\ntools.block()\n"], tools=[block], timeout_s=3
    )
    assert not release.is_set()
    if done.stopped is None:
        assert done.exit_code == 1 and b"ToolTimeout: block timed out" in done.stderr, done
    else:
        assert done.stopped == "timeout", done
    assert done.tools is not None
    last = done.tools.outcomes[-1]
    assert (last.tool, last.outcome, last.abandoned) == ("block", "timeout", True), last


def test_tools_left_running_are_bounded_per_run(
    artifacts_ready: Path, release: threading.Event
) -> None:
    """Four calls are left running; the next two are answered at once without starting. The
    process counts the four tool threads until they end."""
    starts: list[int] = []

    @tool(timeout_s=0.05)
    def stall() -> int:
        """Wait for the check."""
        starts.append(1)
        release.wait(BACKSTOP_S)
        return 1

    before = until_tool_threads_are(0)
    done = wasiverse.run("python", ["-c", SIX_CALLS], tools=[stall])
    assert done.exit_code == 0, done
    assert (
        done.stdout.decode().splitlines()
        == ["stall timed out after 0.05 s"] * 4
        + ["stall timed out: 4 earlier tool calls are still running"] * 2
    ), done.stdout
    assert done.tools is not None
    assert [(o.outcome, o.abandoned) for o in done.tools.outcomes[1:]] == [
        ("timeout", True)
    ] * 4 + [("timeout", False)] * 2
    assert len(starts) == 4
    assert tool_threads_running() == before + 4
    release.set()
    assert until_tool_threads_are(before) == before


STALL_FOUR = """
from host import tools
for i in range(4):
    try:
        tools.stall()
    except TimeoutError:
        pass
print("A done")
"""


def test_one_runs_stalled_tools_do_not_starve_another(
    artifacts_ready: Path, release: threading.Event
) -> None:
    """Run A leaves four tool calls stalled; run B, on another thread, then gets its tool's
    answer. With a pool of tool threads shared between runs, B's tool would wait behind A's."""

    @tool(timeout_s=0.05)
    def stall() -> int:
        """Wait for the check."""
        release.wait(BACKSTOP_S)
        return 1

    @tool(timeout_s=5)
    def instant() -> str:
        """Answer at once."""
        return "now"

    results: dict[str, wasiverse.Completed] = {}

    def call(key: str, code: str, tools: list[object]) -> None:
        results[key] = wasiverse.run("python", ["-c", code], tools=tools)

    a = threading.Thread(target=call, args=("A", STALL_FOUR, [stall]))
    a.start()
    a.join()
    b_code = "from host import tools\nprint(tools.instant())"
    b = threading.Thread(target=call, args=("B", b_code, [instant]))
    b.start()
    b.join()
    assert results["A"].stdout == b"A done\n", results["A"]
    assert results["A"].tools is not None
    assert [o.abandoned for o in results["A"].tools.outcomes[1:]] == [True] * 4
    assert results["B"].stdout == b"now\n", results["B"]
    assert results["B"].tools is not None
    assert results["B"].tools.outcomes[-1].outcome == "ok"


AFTER_THE_TOOL = "from host import tools\ntools.block()\nprint('after the tool')\n"


def test_a_cancel_during_a_tool_call_ends_the_run_cancelled(
    artifacts_ready: Path, release: threading.Event
) -> None:
    """`cancel` set while a tool blocks: the call is answered `cancelled` and the run is named
    "cancelled", with no exit code, no fuel count and nothing the program would print after
    the call."""
    started, cancel = threading.Event(), threading.Event()

    @tool
    def block() -> int:
        """Wait for the check."""
        started.set()
        release.wait(BACKSTOP_S)
        return 1

    def check() -> None:
        if started.wait(BACKSTOP_S):
            cancel.set()

    threading.Thread(target=check, daemon=True).start()
    done = wasiverse.run(
        "python",
        ["-c", AFTER_THE_TOOL],
        tools=[block],
        cancel=cancel,
        timeout_s=None,
        max_fuel=10**15,
    )
    assert (done.stopped, done.exit_code, done.fuel_used, done.stdout) == (
        "cancelled",
        None,
        None,
        b"",
    ), done
    assert done.tools is not None
    last = done.tools.outcomes[-1]
    assert (last.outcome, last.abandoned) == ("cancelled", True)


_CTRL_C_IN_A_TOOL = r"""
import signal, threading
signal.signal(signal.SIGINT, signal.default_int_handler)  # a parent may have ignored it
import wasiverse
from wasiverse.tools import tool

started, release = threading.Event(), threading.Event()
starts = []


@tool
def block() -> int:
    "Wait for ever."
    starts.append(1)
    started.set()
    release.wait()
    return 1


def interrupt():
    started.wait()
    signal.raise_signal(signal.SIGINT)  # os.kill on Windows would end the process


threading.Thread(target=interrupt, daemon=True).start()
try:
    done = wasiverse.run(
        "python", ["-c", "from host import tools\ntools.block()\n"], tools=[block], timeout_s=None
    )
    print("returned", done.stopped)
except KeyboardInterrupt:
    print("KeyboardInterrupt", len(starts))
"""


def test_ctrl_c_during_a_tool_call_raises_and_the_process_can_exit(
    artifacts_ready: Path,
) -> None:
    """Ctrl-C on the main thread while a tool blocks: `run` raises `KeyboardInterrupt`, the
    tool started once, and the process exits though its tool still blocks. In a child process,
    whose timeout is a fail-safe and not a timing."""
    done = subprocess.run(
        [sys.executable, "-c", _CTRL_C_IN_A_TOOL],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=120,
    )
    assert (done.returncode, done.stdout.splitlines()) == (0, ["KeyboardInterrupt 1"]), done.stderr


def test_cancelling_run_async_during_a_tool_call_frees_its_worker(
    artifacts_ready: Path, release: threading.Event
) -> None:
    """The task awaiting `run_async` is cancelled while its tool blocks: it raises
    `CancelledError` with the tool still blocked, and the executor's one worker is free for the
    next call."""
    started = threading.Event()

    @tool
    def block() -> int:
        """Wait for the check."""
        started.set()
        release.wait(BACKSTOP_S)
        return 1

    async def main() -> tuple[bool, bytes]:
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            task = asyncio.create_task(
                wasiverse.run_async(
                    "python", ["-c", AFTER_THE_TOOL], tools=[block], timeout_s=None, executor=pool
                )
            )
            assert await asyncio.to_thread(started.wait, BACKSTOP_S)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            still_blocked = not release.is_set()
            after = await wasiverse.run_async("python", ["-c", "print('next')"], executor=pool)
            return still_blocked, after.stdout

    assert asyncio.run(main()) == (True, b"next\n")


LATE_GATE = """
from host import tools
try:
    tools.transfer(amount=5)
except Exception as e:
    print(type(e).__name__)
print("after the call")
"""


@pytest.mark.parametrize("end", ["timeout", "cancel"])
def test_a_gate_that_allows_late_runs_no_tool(
    artifacts_ready: Path, release: threading.Event, end: str
) -> None:
    """The gate is still deciding when the call is answered `timeout` (the tool's `timeout_s`)
    or `cancelled` (the run's `cancel`, set once the gate is entered). `run` returns; the gate
    then allows; the tool never runs. The gate ran once, and its thread ends."""
    ran: list[int] = []
    gated: list[int] = []
    entered = threading.Event()

    @tool(timeout_s=0.05 if end == "timeout" else None)
    def transfer(amount: int) -> str:
        """Move money."""
        ran.append(amount)
        return "sent"

    def gate(call: ToolCall) -> bool:
        gated.append(call.seq)
        entered.set()
        release.wait(BACKSTOP_S)
        return True

    cancel = threading.Event()
    if end == "cancel":
        threading.Thread(
            target=lambda: entered.wait(BACKSTOP_S) and cancel.set(), daemon=True
        ).start()
    before = until_tool_threads_are(0)
    done = wasiverse.run(
        "python", ["-c", LATE_GATE], tools=[transfer], gate=gate, cancel=cancel, timeout_s=None
    )
    assert done.tools is not None
    last = done.tools.outcomes[-1]
    if end == "timeout":
        assert (done.exit_code, done.stdout) == (0, b"ToolTimeout\nafter the call\n"), done
        assert (last.outcome, last.abandoned) == ("timeout", True)
    else:
        assert (done.stopped, done.stdout) == ("cancelled", b""), done
        assert (last.outcome, last.abandoned) == ("cancelled", True)
    release.set()
    assert until_tool_threads_are(before) == before
    assert (gated, ran) == ([2], [])
