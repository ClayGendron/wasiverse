"""An `async def` tool or gate: awaited on the caller's loop under `run_async`, on a loop of the
call's own under `run`, and cancelled by every end of its call. A tool that must block awaits
an event the check sets; a `timeout_s` only chooses the outcome. Checks whose fault would hang
run in a child process whose timeout is a fail-safe."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse.tools import ToolCall, tool

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# The name of the thread that runs a call's own loop under `run`.
LOOP_THREAD = "wasiverse-tool--loop"
BACKSTOP_S = 60.0


def _loop_threads() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name == LOOP_THREAD}


def _until_tool_threads_are(count: int) -> int:
    """Wait, a bounded number of short rounds, for the process's tool threads to come to
    `count`; give the count seen last."""
    for _ in range(3000):
        if wasiverse.stats()["tool_threads_running"] == count:
            break
        threading.Event().wait(0.01)
    return int(wasiverse.stats()["tool_threads_running"])


def _child(script: str, *args: str) -> list[str]:
    done = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, (done.returncode, done.stderr[-1500:])
    return done.stdout.splitlines()


TOOL_PROGRAM = """
from host import tools
import pandas
r = tools.lookup_region("EMEA")
df = pandas.DataFrame(r["months"])
print(r["code"], int(df["sales"].sum()), list(df.columns))
print(tools.reverse(b"abc\\x00"))
"""


def test_a_program_calls_async_tools_under_run(artifacts_ready: Path) -> None:
    """Two `async def` tools and an async gate under `run`: the tools run on the call's own
    loop thread, which is gone once the call has returned and its threads have ended."""
    seen: list[str] = []

    @tool(read_only=True)
    async def lookup_region(code: str) -> dict[str, Any]:
        """Look up a sales region by its code."""
        await asyncio.sleep(0)
        seen.append(threading.current_thread().name)
        return {"code": code, "months": [{"month": m, "sales": 10 * m} for m in (1, 2, 3)]}

    @tool
    async def reverse(data: bytes) -> bytes:
        """Reverse some bytes."""
        seen.append(threading.current_thread().name)
        return data[::-1]

    async def gate(call: ToolCall) -> bool:
        await asyncio.sleep(0)
        return True

    before_loops = _loop_threads()
    before = _until_tool_threads_are(0)
    done = wasiverse.run("python", ["-c", TOOL_PROGRAM], tools=[lookup_region, reverse], gate=gate)
    assert (done.exit_code, done.stdout) == (0, b"EMEA 60 ['month', 'sales']\nb'\\x00cba'\n"), done
    assert done.tools is not None
    assert [(o.op, o.tool, o.outcome) for o in done.tools.outcomes] == [
        ("list", None, "ok"),
        ("call", "lookup_region", "ok"),
        ("call", "reverse", "ok"),
    ]
    assert seen == [LOOP_THREAD, LOOP_THREAD]
    assert _until_tool_threads_are(before) == before
    assert _loop_threads() - before_loops == set()


def test_run_async_awaits_a_tool_on_the_callers_loop(artifacts_ready: Path) -> None:
    """Under `run_async` the tool awaits a pending future of the caller's own loop, set only
    after the tool says it is awaiting; on any other loop that await would raise."""

    async def main() -> tuple[bytes, str, str | None, dict[str, bool]]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[int] = loop.create_future()
        awaiting = asyncio.Event()
        seen: dict[str, bool] = {}

        @tool
        async def wait_for_the_caller() -> int:
            """Await a future of the caller's loop."""
            seen["same loop"] = asyncio.get_running_loop() is loop
            seen["pending"] = not future.done()
            loop.call_soon_threadsafe(awaiting.set)
            return await future

        async def setter() -> None:
            await awaiting.wait()
            for _ in range(1000):
                await asyncio.sleep(0)
            future.set_result(42)

        setting = asyncio.ensure_future(setter())
        done = await wasiverse.run_async(
            "python",
            ["-c", "from host import tools\nprint(tools.wait_for_the_caller())"],
            tools=[wait_for_the_caller],
        )
        await setting
        assert done.tools is not None
        last = done.tools.outcomes[-1]
        return done.stdout, last.outcome, last.fault, seen

    assert asyncio.run(main()) == (b"42\n", "ok", None, {"same loop": True, "pending": True})


TIMEOUT_THEN_ANOTHER = """
from host import tools, ToolTimeout
try:
    tools.a()
except ToolTimeout as e:
    print(e)
print(tools.b())
"""


def test_a_timeout_cancels_an_async_tool_once(artifacts_ready: Path) -> None:
    """A times out and its started task is cancelled once; B then answers. A's cancel was
    queued on the loop before B's call, so B sees it: the end of A's call cancelled A, not the
    loop's closing at the end of the run."""
    started = threading.Event()
    cancels: list[int] = []

    @tool(timeout_s=0.5)
    async def a() -> int:
        """Wait for ever."""
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancels.append(1)
            raise
        return 1

    @tool
    async def b() -> str:
        """Answer, saying how many cancels A has seen."""
        return f"B's answer; A cancelled {len(cancels)}"

    done = wasiverse.run("python", ["-c", TIMEOUT_THEN_ANOTHER], tools=[a, b])
    want = b"a timed out after 0.5 s\nB's answer; A cancelled 1\n"
    assert (done.exit_code, done.stdout) == (0, want), done
    assert done.tools is not None
    assert [(o.tool, o.outcome, o.abandoned) for o in done.tools.outcomes[1:]] == [
        ("a", "timeout", True),
        ("b", "ok", False),
    ]
    assert (started.is_set(), cancels) == (True, [1])


_ASYNC_TOOL_CHILD = r"""
import asyncio, signal, sys, threading
import wasiverse
from wasiverse.tools import tool

case = sys.argv[1]
started, cancel = threading.Event(), threading.Event()
cancels = []


@tool
async def block() -> int:
    "Wait for ever."
    started.set()
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        cancels.append(1)
        raise
    return 1


code = "from host import tools\ntools.block()\nprint('after the tool')\n"


def loop_ended():
    for _ in range(3000):
        if wasiverse.stats()["tool_threads_running"] == 0:
            break
        threading.Event().wait(0.01)
    return not any(t.name == "wasiverse-tool--loop" for t in threading.enumerate())


if case == "deadline":
    r = wasiverse.run("python", ["-c", code], tools=[block], timeout_s=3)
    ended = loop_ended()
    print(r.tools.outcomes[-1].outcome, r.tools.outcomes[-1].message, cancels, ended)
    cancels.clear()

    async def main():
        return await wasiverse.run_async("python", ["-c", code], tools=[block], timeout_s=3)

    r = asyncio.run(main())
    print(r.tools.outcomes[-1].outcome, r.tools.outcomes[-1].message, cancels)
elif case == "async":
    import concurrent.futures

    pool = concurrent.futures.ThreadPoolExecutor(1)

    async def main():
        task = asyncio.create_task(
            wasiverse.run_async(
                "python", ["-c", code], tools=[block], timeout_s=None, executor=pool
            )
        )
        await asyncio.to_thread(started.wait, 120)
        task.cancel()
        try:
            await task
            print("not cancelled")
        except asyncio.CancelledError:
            print("cancelled", cancels)
        print((await wasiverse.run_async("python", ["-c", "print('next')"], executor=pool)).stdout)

    asyncio.run(main())
elif case == "cancel":
    def check():
        started.wait()
        cancel.set()

    threading.Thread(target=check, daemon=True).start()
    r = wasiverse.run(
        "python", ["-c", code], tools=[block], cancel=cancel, timeout_s=None, max_fuel=10**15
    )
    last = r.tools.outcomes[-1]
    ended = loop_ended()
    print(r.stopped, r.exit_code, r.fuel_used, r.stdout, last.outcome, last.abandoned, cancels,
          ended)
elif case == "ctrl-c":
    signal.signal(signal.SIGINT, signal.default_int_handler)  # a parent may have ignored it

    def interrupt():
        started.wait()
        signal.raise_signal(signal.SIGINT)  # os.kill on Windows would end the process

    threading.Thread(target=interrupt, daemon=True).start()
    try:
        r = wasiverse.run("python", ["-c", code], tools=[block], timeout_s=None)
        print("returned", r.stopped)
    except KeyboardInterrupt:
        print("KeyboardInterrupt", cancels, loop_ended())
"""


def test_the_runs_deadline_cancels_an_async_tool(artifacts_ready: Path) -> None:
    """An async tool with no timeout of its own is answered at the run's 3 s limit and its task
    is cancelled once, under `run` (whose loop thread then ends) and under `run_async`. Takes
    about 8 s."""
    assert _child(_ASYNC_TOOL_CHILD, "deadline") == [
        "timeout block timed out at the run's timeout [1] True",
        "timeout block timed out at the run's timeout [1]",
    ]


def test_cancelling_run_async_cancels_its_async_tool(artifacts_ready: Path) -> None:
    """The task awaiting `run_async` is cancelled during an async tool: the tool's task is
    cancelled once, and the executor's one worker is free for the next call."""
    assert _child(_ASYNC_TOOL_CHILD, "async") == ["cancelled [1]", "b'next\\n'"]


def test_a_cancel_during_an_async_tool_ends_the_run_cancelled(artifacts_ready: Path) -> None:
    """`cancel` set during an async tool: the run is named "cancelled" with no exit code, no
    fuel count and nothing printed after the call, the tool's task is cancelled once, and the
    call's loop thread ends."""
    assert _child(_ASYNC_TOOL_CHILD, "cancel") == [
        "cancelled None None b'' cancelled True [1] True"
    ]


def test_ctrl_c_during_an_async_tool(artifacts_ready: Path) -> None:
    """Ctrl-C during an async tool: `run` raises `KeyboardInterrupt`, the tool's task is
    cancelled once, and the call's loop thread ends."""
    assert _child(_ASYNC_TOOL_CHILD, "ctrl-c") == ["KeyboardInterrupt [1] True"]


SIX_CALLS = """
from host import tools
for i in range(6):
    try:
        tools.stall()
    except TimeoutError as e:
        print(e)
"""


def test_async_tools_that_ignore_their_cancel_are_bounded(artifacts_ready: Path) -> None:
    """Four calls whose tasks ignore their cancel are left running, then two are answered at
    once without starting. `run` returns without waiting for the tasks; the process counts
    their threads, and the call's loop thread, until they end once the tasks are let go."""
    starts: list[int] = []
    held: dict[str, Any] = {}

    @tool(timeout_s=0.5)
    async def stall() -> int:
        """Ignore every cancel until let go."""
        starts.append(1)
        if "event" not in held:
            held["event"], held["loop"] = asyncio.Event(), asyncio.get_running_loop()
        while True:
            try:
                await held["event"].wait()
                return 1
            except asyncio.CancelledError:
                continue

    def let_go() -> None:
        if "loop" in held:
            held["loop"].call_soon_threadsafe(held["event"].set)

    before = _until_tool_threads_are(0)
    result: dict[str, wasiverse.Completed] = {}
    call = threading.Thread(
        target=lambda: result.update(
            done=wasiverse.run("python", ["-c", SIX_CALLS], tools=[stall])
        ),
        daemon=True,
    )
    call.start()
    call.join(120)  # a fail-safe: `run` must return without waiting for the tasks
    if call.is_alive():
        let_go()
        pytest.fail("run waited for the tasks that ignore their cancel")
    try:
        done = result["done"]
        assert done.exit_code == 0, done
        assert (
            done.stdout.decode().splitlines()
            == ["stall timed out after 0.5 s"] * 4
            + ["stall timed out: 4 earlier tool calls are still running"] * 2
        ), done.stdout
        assert len(starts) == 4
        # four threads that started the calls, and the call's loop thread
        assert wasiverse.stats()["tool_threads_running"] == before + 5
    finally:
        let_go()
    assert _until_tool_threads_are(before) == before
    assert not _loop_threads()


def test_one_runs_blocked_loop_does_not_starve_another(artifacts_ready: Path) -> None:
    """Run A's async tool blocks its own loop; run B, on another thread, gets its async tool's
    answer. With one loop for the whole process, B would wait behind A."""
    blocking, release = threading.Event(), threading.Event()

    @tool(timeout_s=0.5)
    async def hog() -> int:
        """Block the loop it runs on."""
        blocking.set()
        release.wait(BACKSTOP_S)  # sync code inside a coroutine: the loop is held
        return 1

    @tool(timeout_s=5)
    async def instant() -> str:
        """Answer at once."""
        return "now"

    results: dict[str, wasiverse.Completed] = {}

    def call(key: str, code: str, tools: list[object]) -> None:
        results[key] = wasiverse.run("python", ["-c", code], tools=tools)

    code_a = (
        "from host import tools\ntry:\n    tools.hog()\nexcept TimeoutError:\n    print('A done')"
    )
    try:
        a = threading.Thread(target=call, args=("A", code_a, [hog]))
        a.start()
        a.join()
        b_code = "from host import tools\nprint(tools.instant())"
        b = threading.Thread(target=call, args=("B", b_code, [instant]))
        b.start()
        b.join()
    finally:
        release.set()
    assert blocking.is_set()
    assert results["A"].stdout == b"A done\n", results["A"]
    assert results["B"].stdout == b"now\n", results["B"]
    assert results["B"].tools is not None
    assert results["B"].tools.outcomes[-1].outcome == "ok"


TWO_CALLS = "from host import tools\nprint(tools.nap(1), tools.nap(2))\n"


def test_fuel_is_the_same_for_async_tools_and_their_sync_twins(artifacts_ready: Path) -> None:
    """Under a fixed seed, one program of two tool calls spends the same fuel with an `async
    def` tool as with its `def` twin, and the same whatever its async tool awaits."""
    turns = {"n": 0}

    @tool(name="nap")
    async def nap_async(n: int) -> int:
        """Nap."""  # the same descriptor as its twin's: the same frames, the same fuel
        for _ in range(turns["n"]):
            await asyncio.sleep(0)
        return n

    @tool(name="nap")
    def nap_sync(n: int) -> int:
        """Nap."""
        return n

    determinism = wasiverse.Determinism.deterministic(bytes(range(32)))
    used = []
    for nap, turns["n"] in ((nap_async, 0), (nap_async, 50), (nap_sync, 0)):
        done = wasiverse.run("python", ["-c", TWO_CALLS], tools=[nap], determinism=determinism)
        assert (done.exit_code, done.stdout) == (0, b"1 2\n"), done
        assert done.tools is not None
        assert [o.outcome for o in done.tools.outcomes] == ["ok"] * 3
        used.append(done.fuel_used)
    assert used[0] is not None and used[0] == used[1] == used[2], used
