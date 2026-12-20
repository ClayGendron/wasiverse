"""A session's life is wasiverse's: Python's layer asks it and keeps no phase, clock, turn slot,
or reaper of its own. These checks hold that, and the answers Python's caller gets from it."""

from __future__ import annotations

import ast
import asyncio
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import wasiverse
from wasiverse._process import process
from wasiverse.tools import tool

from tests_wasiverse._fixtures import REPO_ROOT, _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_session_cases import CALLING_HANDLER, CallerCalls

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# The two files that kept a session's life in Python, and the names that kept it.
_SESSION_FILES = ("python/wasiverse/_session.py", "python/wasiverse/_process.py")
_LIFE_NAMES = frozenset(
    {
        "_phase",
        "_SessionPhase",
        "_TRANSITIONS",
        "_transition",
        "_turn_done",
        "_turn_thread_id",
        "_claim_turn_slot",
        "_release_turn_slot",
        "_had_completed_turn",
        "_close_requested",
        "_closed_event",
        "_opened_at",
        "_last_activity",
        "_idle_s",
        "_lifetime_s",
        "_check_clock_bounds_locked",
        "_reap_if_expired",
        "reap_sessions",
        "_reaper_loop",
        "_reaper_thread",
        "_reaper_stop",
        "_ensure_reaper_locked",
    }
)
# A wasiverse backstop: long enough never to be reached when the product works, and failing the
# check by name when it does not.
BACKSTOP_S = 60.0
# A bound so small that the session is past it as soon as it opens.
AT_ONCE_S = 0.001


def _names_in(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            found.add(node.name)
    return found


def _called(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


@pytest.mark.parametrize("path", _SESSION_FILES)
def test_python_keeps_no_session_life_of_its_own(path: str) -> None:
    # No phase enum, no read of a clock, no turn slot, and no reaper thread. The reference to
    # the active turn's cancel event is allowed: a close sets it, so a tool's wait in Python ends.
    tree = ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))
    left = sorted(_names_in(tree) & _LIFE_NAMES)
    assert left == [], left
    enums = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and any("Enum" in ast.unparse(base) for base in node.bases)
    ]
    assert enums == [], enums
    calls = [_called(node) for node in ast.walk(tree) if isinstance(node, ast.Call)]
    clocks = [c for c in calls if c in {"clock", "monotonic", "perf_counter", "time"}]
    assert clocks == [], clocks
    threads = [c for c in calls if c == "Thread"]
    assert threads == [], threads


def test_session_busy_is_a_public_runtime_error() -> None:
    assert issubclass(wasiverse.SessionBusy, RuntimeError)
    assert "SessionBusy" in wasiverse.__all__
    # The binding raises a class of its own for it, which Python's layer turns into the public one.
    from wasiverse import _native
    from wasiverse._process import translate_native_error

    process().load_native()
    raised = translate_native_error(_native.NativeSessionBusy("a step is in flight; wait for it"))
    assert type(raised) is wasiverse.SessionBusy
    assert str(raised) == "a step is in flight; wait for it"


def test_a_second_turn_or_a_snapshot_during_a_turn_raises_session_busy(
    artifacts_ready: Path,
) -> None:
    caught: list[BaseException] = []

    @tool
    def again() -> str:
        """Ask the session for a turn and for a snapshot while its own turn runs."""
        for ask in (lambda: sess.run("pass\n"), sess.snapshot):
            try:
                ask()
            except BaseException as e:
                caught.append(e)
        return "asked"

    with wasiverse.open_session("python", tools=[again]) as sess:
        done = sess.run("from host import tools\nprint(tools.again())\n")
        assert done.stdout == b"asked\n", done.stderr
        assert [type(e) for e in caught] == [wasiverse.SessionBusy] * 2, caught
        assert [str(e) for e in caught] == ["a turn is already running in this session"] * 2
        # The refusals left the session as it was.
        assert sess.ended_reason is None
        assert sess.run("print(1)\n").stdout == b"1\n"


def test_a_refused_second_turn_leaves_the_running_turns_cancel_working(
    artifacts_ready: Path,
) -> None:
    """A turn refused as busy took nothing from the turn that runs: the caller's `cancel` still
    stops that turn. The fuel limit only bounds the check where the cancel is lost."""
    cancel = threading.Event()
    caught: list[BaseException] = []

    @tool
    def again() -> str:
        """Ask for a second turn while the first runs, then cancel the first."""
        try:
            sess.run("pass\n")
        except BaseException as e:
            caught.append(e)
        cancel.set()
        return "asked"

    with wasiverse.open_session("python", tools=[again]) as sess:
        done = sess.run(
            "from host import tools\ntools.again()\nwhile True:\n    pass\n",
            cancel=cancel,
            max_fuel=3_000_000_000,
        )
        assert [type(e) for e in caught] == [wasiverse.SessionBusy], caught
        assert done.stopped == "cancelled"


def test_a_snapshot_needs_a_turn_of_the_sessions_own_that_returned(
    artifacts_ready: Path,
) -> None:
    words = "snapshot failed (no turn): a snapshot needs a turn that returned: run a turn first"
    with wasiverse.open_session("python") as sess:
        with pytest.raises(wasiverse.SnapshotFailed) as early:
            sess.snapshot()
        assert (str(early.value), early.value.reason) == (words, "no turn")
        sess.run("seen = 1\n")
        made = sess.snapshot()
    # A session from a snapshot is refused the same way until a turn of its own returned.
    with wasiverse.open_session("python", snapshot=made) as again:
        with pytest.raises(wasiverse.SnapshotFailed) as from_snapshot:
            again.snapshot()
        assert str(from_snapshot.value) == words
        assert again.run("print(seen)\n").stdout == b"1\n"
        again.snapshot()


def test_an_idle_session_ends_on_its_own_and_skips_its_shutdown(artifacts_ready: Path) -> None:
    idle = wasiverse.open_session("python", idle_timeout_s=AT_ONCE_S)
    try:
        assert process().wait_session_ended(idle, BACKSTOP_S) == "idle"
        assert (idle.ended_reason, idle.shutdown_outcome) == ("idle", "skipped")
        with pytest.raises(wasiverse.SessionEnded) as ended:
            idle.run("print(1)\n")
        assert str(ended.value) == "the session has ended: idle"
        with pytest.raises(wasiverse.SessionEnded):
            idle.snapshot()
    finally:
        idle.close()
    # A close after the end changes nothing.
    assert (idle.ended_reason, idle.shutdown_outcome) == ("idle", "skipped")


def test_a_session_given_a_lifetime_ends_at_it(artifacts_ready: Path) -> None:
    with (
        wasiverse.open_session("python", idle_timeout_s=None) as kept,
        wasiverse.open_session("python", idle_timeout_s=None, lifetime_s=AT_ONCE_S) as bounded,
    ):
        assert process().wait_session_ended(bounded, BACKSTOP_S) == "lifetime"
        assert bounded.shutdown_outcome == "skipped"
        assert kept.ended_reason is None
        assert kept.run("print(2)\n").stdout == b"2\n"


@pytest.mark.parametrize("bound", ["idle", "lifetime"])
@pytest.mark.parametrize("tools", [False, True], ids=["host", "tools"])
def test_a_timers_end_runs_no_exit_handler_and_calls_nothing_of_the_callers(
    artifacts_ready: Path, tmp_path: Path, bound: str, tools: bool
) -> None:
    """A session the timer ends, at its idle time or its lifetime, skips its program's
    shutdown: no exit handler runs, and no host function, tool, or gate of the caller's is
    called on the timer's thread."""
    caller = CallerCalls()
    limit = {"idle": "idle_timeout_s", "lifetime": "lifetime_s"}[bound]
    limits = {"idle_timeout_s": None, "lifetime_s": None, limit: 3}
    grant = wasiverse.Grant(tmp_path, "/w", writable=True)
    if tools:
        s = wasiverse.open_session(
            "python", grants=[grant], tools=[caller.ping], gate=caller.gate, **limits
        )
    else:
        s = wasiverse.open_session("python", grants=[grant], on_host_call=caller.host, **limits)
    try:
        assert s.run(CALLING_HANDLER).exit_code == 0
        assert process().wait_session_ended(s, BACKSTOP_S) == bound
        assert s.shutdown_outcome == "skipped"
    finally:
        s.close()
    assert caller.calls == []
    assert not (tmp_path / "seen.txt").exists()


def test_a_turn_asked_for_after_another_thread_closed_the_session_is_told_it_ended(
    artifacts_ready: Path,
) -> None:
    sess = wasiverse.open_session("python")
    closer = threading.Thread(target=sess.close)
    closer.start()
    closer.join(BACKSTOP_S)
    assert not closer.is_alive()
    with pytest.raises(wasiverse.SessionEnded) as ended:
        sess.run("print(1)\n")
    assert str(ended.value) == "the session has ended: closed"


@pytest.mark.parametrize("kind", ["a thread's tool", "a task's tool"])
def test_a_cancelled_task_ends_its_turn_cancelled_while_it_waits_on_a_tool(
    kind: str, artifacts_ready: Path
) -> None:
    """A task cancelled while its turn waits on a tool ends the turn, and the session,
    `cancelled`: the same reason a cancel gives when it lands while the program runs."""
    release = threading.Event()

    async def main() -> str | None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()

        @tool
        def block() -> str:
            """Block on a thread until the check lets go."""
            loop.call_soon_threadsafe(entered.set)
            release.wait(60)
            return "ok"

        @tool
        async def wait() -> str:
            """Wait on the caller's loop until cancelled."""
            entered.set()
            await asyncio.Event().wait()
            return "ok"

        name = "block" if kind == "a thread's tool" else "wait"
        sess = wasiverse.open_session("python", tools=[block, wait])
        try:
            task = asyncio.ensure_future(
                sess.run_async(f"from host import tools\ntools.{name}()\n")
            )
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return sess.ended_reason
        finally:
            release.set()
            sess.close()

    assert asyncio.run(main()) == "cancelled"


_CTRL_C = """
import signal
signal.signal(signal.SIGINT, signal.default_int_handler)
import wasiverse
from wasiverse.tools import tool

@tool
def go() -> str:
    "Send this process Ctrl-C."
    signal.raise_signal(signal.SIGINT)
    return "sent"

s = wasiverse.open_session("python", tools=[go])
try:
    s.run("from host import tools\\ntools.go()\\nwhile True:\\n    pass\\n", max_fuel=3_000_000_000)
    print("returned", s.ended_reason)
except KeyboardInterrupt:
    print("KeyboardInterrupt", s.ended_reason)
"""


def test_ctrl_c_during_a_turn_raises_and_ends_the_session_cancelled(artifacts_ready: Path) -> None:
    """Ctrl-C that arrives while a turn waits on a tool stops the program once the tool
    returns, is raised again, and leaves the session ended `cancelled`."""
    done = subprocess.run(
        [sys.executable, "-c", _CTRL_C],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=300,  # a child that hangs fails here by name; the fuel limit bounds the loop
    )
    assert done.stdout.splitlines() == ["KeyboardInterrupt cancelled"], done.stderr
