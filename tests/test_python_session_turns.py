"""A Python session's turns: what carries from one turn to the next, what a turn prints, which
mistakes and errors leave the session open, and which endings close it."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
import wasiverse

from tests._embedding_cases import MemoryProvider
from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._python_session_cases import LOOP, handler_writing

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


@pytest.mark.parametrize(
    ("args", "options", "error"),
    [
        ((b"x",), {}, TypeError),
        (("a\0b",), {}, ValueError),
        (("\ud800",), {}, ValueError),
        (("1",), {"timeout_s": -1}, ValueError),
        (("1",), {"max_fuel": -1}, ValueError),
        (("1",), {"max_output_bytes": -1}, ValueError),
        (("1",), {"cancel": "yes"}, TypeError),
    ],
    ids=["bytes", "nul", "surrogate", "timeout", "fuel", "output", "cancel"],
)
def test_a_mistaken_turn_is_refused_and_the_session_stays_open(
    artifacts_ready: Path, args: tuple[object, ...], options: dict[str, object], error: type
) -> None:
    with wasiverse.open_session("python") as s:
        s.run("x = 1")
        with pytest.raises(error):
            s.run(*args, **options)  # type: ignore[arg-type]
        assert s.ended_reason is None
        assert s.run("print(x)").stdout == b"1\n"


def test_names_functions_classes_and_frames_cross_turns(artifacts_ready: Path) -> None:
    with wasiverse.open_session("python") as s:
        turns = [
            "x = 41",
            "def double(v): return v * 2",
            "class P: k = 1",
            "square = lambda v: v * v",
            "import pandas as pd; df = pd.DataFrame({'a': [1, 2, 3]})",
            "print(double(x) + P.k, square(3), int(df.a.sum()))",
        ]
        results = [s.run(t) for t in turns]
        assert all(r.exit_code == 0 for r in results), [r.stderr for r in results]
        assert results[-1].stdout == b"83 9 6\n"
        assert s.ended_reason is None


def test_the_last_expression_of_a_turn_is_printed(artifacts_ready: Path) -> None:
    """As in the interactive interpreter: a bare expression prints its value, `None` prints
    nothing, and `_` holds the last value printed."""
    with wasiverse.open_session("python") as s:
        assert s.run("x = 41").stdout == b""
        assert s.run("x + 1").stdout == b"42\n"
        assert s.run("None").stdout == b""
        assert s.run("print(1); 2").stdout == b"1\n2\n"
        assert s.run("_ * 2").stdout == b"4\n"
        assert s.run("def f(): pass").stdout == b""


def test_an_exception_or_a_system_exit_keeps_the_session(artifacts_ready: Path) -> None:
    """A turn that raises exits 1 with a traceback that names its turn and shows its line, and
    one that raises `SystemExit` exits with its status; neither ends the session."""
    with wasiverse.open_session("python") as s:
        assert s.run("x = 1\ndef boom():\n    raise ValueError('from turn 1')").exit_code == 0
        r = s.run("1/0")
        assert r.exit_code == 1 and r.stderr.endswith(b"ZeroDivisionError: division by zero\n")
        assert b'File "<turn 2>", line 1' in r.stderr and b"1/0" in r.stderr, r.stderr
        r = s.run("boom()")
        assert r.exit_code == 1 and b"raise ValueError('from turn 1')" in r.stderr, r.stderr
        assert s.run("raise SystemExit(3)").exit_code == 3
        r = s.run("import sys; sys.exit('bye')")
        assert (r.exit_code, r.stderr) == (1, b"bye\n"), r
        assert s.run("print(x)").stdout == b"1\n"
        assert s.ended_reason is None


@pytest.mark.parametrize(("call", "status"), [("exit(5)", 5), ("quit()", 0)])
def test_exit_and_quit_end_the_session_through_its_shutdown(
    artifacts_ready: Path, tmp_path: Path, call: str, status: int
) -> None:
    """As in Jupyter, `sys.exit()` and `raise SystemExit` end a turn and keep the session, while
    `exit()` and `quit()` end the session: the turn stops there with its status, the program's
    exit handlers run, and a later turn is told the session ended `quit`."""

    s = wasiverse.open_session("python", grants=[wasiverse.Grant(tmp_path, "/w", writable=True)])
    try:
        s.run(handler_writing("/w/h.txt"))
        kept = s.run("import sys\ntry:\n    sys.exit(3)\nexcept SystemExit:\n    pass")
        assert kept.exit_code == 0
        assert s.run("raise SystemExit(3)").exit_code == 3 and s.ended_reason is None
        r = s.run(f"print('a'); {call}; print('b')")
        assert (r.exit_code, r.stopped, r.stdout) == (status, None, b"a\n"), r
        assert (tmp_path / "h.txt").read_text() == "ran"
        assert (s.ended_reason, s.shutdown_outcome) == ("quit", "finished")
        with pytest.raises(wasiverse.SessionEnded) as e:
            s.run("pass")
        assert e.value.reason == "quit"
    finally:
        s.close()


def test_exit_caught_by_the_turn_still_ends_the_session(artifacts_ready: Path) -> None:
    """A turn that catches the `SystemExit` of `exit()` runs on to its end, and the session
    still ends `quit` once the turn returns."""
    s = wasiverse.open_session("python")
    try:
        r = s.run(
            "import sys\ntry:\n    exit(3)\nexcept SystemExit:\n    pass\n"
            "print(repr(sys.stdin.read()))"
        )
        assert (r.exit_code, r.stdout) == (0, b"''\n"), r
        assert s.ended_reason == "quit"
    finally:
        s.close()


def test_os_exit_and_each_stopped_turn_end_the_session(artifacts_ready: Path) -> None:
    """`os._exit` ends the session `exit` with its status and no shutdown; a turn stopped by
    its fuel, its time or its cancel ends the session with the same word, and no session is
    left counted as open."""
    before = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("python")
    r = s.run("import os; os._exit(4)")
    assert (r.exit_code, r.stopped) == (4, None), r
    assert (s.ended_reason, s.shutdown_outcome) == ("exit", "skipped")
    with pytest.raises(wasiverse.SessionEnded) as e:
        s.run("1")
    assert e.value.reason == "exit"
    assert wasiverse.stats()["sessions_open"] == before

    s = wasiverse.open_session("python", max_fuel=10**9)
    r = s.run(LOOP)
    assert (r.stopped, r.exit_code, s.ended_reason) == ("out of fuel", None, "out of fuel"), r
    with pytest.raises(wasiverse.SessionEnded):
        s.run("print('after')")

    s = wasiverse.open_session("python")
    r = s.run(LOOP, timeout_s=0.5)
    assert (r.stopped, s.ended_reason, s.shutdown_outcome) == ("timeout", "timeout", "skipped")

    stop = threading.Event()

    def halt() -> str:
        """Set the turn's cancel."""
        stop.set()
        return "set"

    s = wasiverse.open_session("python", tools=[halt])
    r = s.run("from host import tools\ntools.halt()\n" + LOOP, cancel=stop, max_fuel=10**10)
    assert (r.stopped, s.ended_reason) == ("cancelled", "cancelled"), r
    assert wasiverse.stats()["sessions_open"] == before


def test_a_cancel_set_before_the_turn_runs_nothing_and_ends_the_session(
    artifacts_ready: Path,
) -> None:
    """A turn a cancel stopped ends its session, whenever the cancel was set, so `stopped` alone
    says the session ended. The file an earlier turn left open is closed as at any stop: what
    that turn wrote reached the mount as it ended, and nothing of this turn's runs."""
    provider = MemoryProvider({})
    mount = wasiverse.Mount(provider, "/work", writable=True)
    with wasiverse.open_session("python", mounts=[mount]) as s:
        s.run(
            "import os\nfd = os.open('/work/f.txt', os.O_WRONLY | os.O_CREAT)\nos.write(fd, b'a')\n"
        )
        early = threading.Event()
        early.set()
        r = s.run("os.write(fd, b'b')\nprint('ran')", cancel=early)
        assert (r.stopped, r.exit_code, r.fuel_used, r.stdout) == ("cancelled", None, None, b"")
        assert r.files is not None and r.files.refused == ()
        assert (s.ended_reason, s.shutdown_outcome) == ("cancelled", "skipped")
        with pytest.raises(wasiverse.SessionEnded) as ended:
            s.run("print(1)")
        assert ended.value.reason == "cancelled"
    assert provider.tree["/f.txt"] == b"a"


def test_a_cancel_set_in_a_provider_call_ends_the_turn_and_the_session_after_that_call(
    artifacts_ready: Path,
) -> None:
    """A provider that sets the turn's `cancel` in its third call ends the turn "cancelled" and
    the session with it, after exactly three calls: once the caller has asked to stop, the
    provider is asked for nothing more, at the turn's end or at the close."""
    event = threading.Event()
    calls = [0]

    class Stops:
        def stat(self, path: str) -> wasiverse.Stat:
            calls[0] += 1
            if calls[0] == 3:
                event.set()
            return wasiverse.Stat("file")

        def list(self, path: str) -> wasiverse.Errno:
            return wasiverse.Errno.ENOTDIR

        def read(self, path: str) -> bytes:
            return b""

    code = "import os\nwhile True:\n    try:\n        os.stat('/work/x')\n    except OSError:\n"
    code += "        pass\n"
    with wasiverse.open_session("python", mounts=[wasiverse.Mount(Stops(), "/work")]) as s:
        r = s.run(code, cancel=event, timeout_s=None)
        assert (r.stopped, s.ended_reason, calls[0]) == ("cancelled", "cancelled", 3), r
    assert calls[0] == 3


def test_a_turn_stopped_at_the_sessions_lifetime_ends_it_at_its_lifetime(
    artifacts_ready: Path,
) -> None:
    """A turn that runs into the session's lifetime is stopped for time, and the session says
    it ended because its lifetime passed, the word its caller set the bound with."""
    s = wasiverse.open_session("python", idle_timeout_s=None, lifetime_s=1.0)
    try:
        r = s.run(LOOP, timeout_s=None, max_fuel=10**11)
        assert r.stopped == "timeout", r
        assert s.ended_reason == "lifetime"
    finally:
        s.close()


def test_the_programs_own_code_cannot_make_a_turn_raise_in_the_host(artifacts_ready: Path) -> None:
    """A turn that rewires the session's own machinery inside the program, or registers exit
    handlers and exits strangely, gets a result like any other turn, and the session goes on."""
    with wasiverse.open_session("python") as s:
        assert s.run("import _reactor\n_reactor.turn = lambda s, e: -1").exit_code == 0
        assert s.run("print(1)").stdout == b"1\n"
        assert s.run("_reactor._exit_code = lambda e: 300\nraise SystemExit").exit_code == 44
        assert s.run("_reactor._exit_code = lambda e: 'x'\nraise SystemExit").exit_code == 1
        assert s.run("del __import__('sys').modules['_reactor']").exit_code == 0
        assert s.run("print(2)").stdout == b"2\n"
        assert s.run("import atexit\natexit.register(print, 'handler ran')").exit_code == 0
        raising = (
            "def _raise(e):\n    raise SystemExit(9)\n"
            "_reactor._exit_code = _raise\nraise SystemExit"
        )
        r = s.run(raising)
        assert (r.exit_code, s.ended_reason) == (1, None), r
        assert b"handler ran" not in r.stdout + r.stderr
        assert s.run("print(3)").stdout == b"3\n"


def test_a_turn_frees_a_deeply_nested_structure(artifacts_ready: Path) -> None:
    with wasiverse.open_session("python") as s:
        r = s.run("x = []\nfor i in range(20000): x = [x]\ndel x\nprint('freed')")
        assert (r.exit_code, r.stopped, r.stdout) == (0, None, b"freed\n"), r
        assert s.ended_reason is None
        assert s.run("print('on')").stdout == b"on\n"


def test_running_out_of_memory_is_an_error_of_the_turn_not_the_end(artifacts_ready: Path) -> None:
    """Under a memory limit, an allocation too large for it, a heap filled to the limit, and a
    turn whose code has no room left to be read each raise `MemoryError` in the program; the
    session goes on, and frees the memory when told."""
    with wasiverse.open_session("python", max_memory_bytes=256 << 20) as s:
        r = s.run("import numpy as np\nnp.zeros(300_000_000, np.int8)")
        assert r.exit_code == 1 and b"_ArrayMemoryError" in r.stderr, r
        fill = (
            "keep = []\n"
            "try:\n    while True:\n        keep.append(bytearray(1 << 16))\n"
            "except MemoryError:\n    pass\n"
        )
        assert s.run(fill).exit_code == 0
        big = s.run("#" + "x" * (1 << 20))
        assert big.exit_code == 1, big
        assert big.stderr.decode().strip().splitlines()[-1].startswith("MemoryError"), big.stderr
        assert s.run("del keep").exit_code == 0
        assert s.ended_reason is None
        assert s.run("print('on')").stdout == b"on\n"


def test_a_heap_filled_to_its_last_bytes_leaves_the_next_turn_room(artifacts_ready: Path) -> None:
    """A turn that fills the heap down to its smallest objects and catches the `MemoryError`
    leaves the next turn room to read its code and free that memory."""
    fill = (
        "keep = []\nfor size in (1 << 16, 1 << 10, 64, 8):\n    try:\n        while True:\n"
        "            keep.append(bytearray(size))\n    except MemoryError:\n        pass\n"
    )
    with wasiverse.open_session("python", max_memory_bytes=64 << 20) as s:
        assert s.run(fill).exit_code == 0
        freed = s.run("del keep")
        assert (freed.exit_code, freed.stderr) == (0, b""), freed
        after = s.run("print('ok')")
        assert after.stdout == b"ok\n" and s.ended_reason is None, after


def test_a_trivial_turn_spends_only_its_own_work(artifacts_ready: Path) -> None:
    """A turn after the first, on a heap with room, does not pay again for setting the session
    up: `x = 1` runs inside 400,000 instructions and the session goes on."""
    with wasiverse.open_session("python", max_fuel=10**9) as s:
        assert s.run("pass").exit_code == 0
        done = s.run("x = 1", max_fuel=400_000)
        assert (done.exit_code, done.stopped, s.ended_reason) == (0, None, None), done
        assert s.run("print(x)").stdout == b"1\n"


def test_fuel_output_and_tool_limits_hold_for_each_turn(artifacts_ready: Path) -> None:
    """A session's fuel, output and tool request limits bound each turn on its own: three turns
    that each fit the fuel limit run though together they pass it, a turn after a cut one
    prints in full, and each turn has its own tool requests."""
    work = "def work():\n    t = 0\n    for i in range(300_000):\n        t += i\n    return t\n"
    with wasiverse.open_session("python", max_fuel=10**10) as probe:
        probe.run(work)
        cost = probe.run("work()").fuel_used
    assert cost is not None
    budget = cost * 3 // 2
    with wasiverse.open_session("python", max_fuel=budget) as s:
        assert s.run(work).exit_code == 0
        used = [s.run("work()") for _ in range(3)]
        assert all(r.exit_code == 0 and (r.fuel_used or 0) <= budget for r in used), used
        assert sum(r.fuel_used or 0 for r in used) > budget
    with wasiverse.open_session("python", max_output_bytes=1000) as s:
        r = s.run("print('x' * 1999)")
        assert (len(r.stdout), r.truncated) == (1000, ("stdout",)), r
        r = s.run("print('ok')")
        assert (r.stdout, r.truncated) == (b"ok\n", ()), r

    def ping() -> str:
        """Answer."""
        return "pong"

    with wasiverse.open_session("python", tools=[ping], max_tool_requests=2) as s:
        a = s.run("from host import tools\ntools.ping()")
        assert a.tools is not None
        assert [(o.op, o.outcome) for o in a.tools.outcomes] == [("list", "ok"), ("call", "ok")]
        b = s.run(
            "for _ in range(3):\n    try:\n        tools.ping()\n    except Exception:\n"
            "        pass\n"
        )
        assert b.tools is not None
        assert [o.outcome for o in b.tools.outcomes] == ["ok", "ok", "budget_exceeded"], b.tools
        c = s.run("tools.ping(); tools.ping()")
        assert c.tools is not None
        assert [(o.op, o.outcome) for o in c.tools.outcomes] == [("call", "ok"), ("call", "ok")]


SIX = [
    "pass",
    "x = 41",
    "def double(v): return v * 2",
    "class P: k = 1",
    "square = lambda v: v * v",
    "print(double(x) + P.k, square(3))",
]


def test_the_same_turns_cost_the_same_fuel_in_two_sessions(artifacts_ready: Path) -> None:
    """Fuel is a count a caller can budget by: turns two to six of two sessions given the same
    code agree within 1,000 instructions."""
    counts = []
    for _ in range(2):
        with wasiverse.open_session("python", max_fuel=10**10) as s:
            counts.append([s.run(t).fuel_used or 0 for t in SIX])
    spread = max(abs(a - b) for a, b in zip(counts[0][1:], counts[1][1:], strict=True))
    assert spread <= 1000, counts


READ = "import time\nprint(time.monotonic_ns())\n"


def test_monotonic_time_never_runs_backwards_between_a_sessions_turns(
    artifacts_ready: Path,
) -> None:
    readings: list[int] = []
    with wasiverse.open_session("python") as session:
        for _ in range(4):
            done = session.run(READ)
            assert (done.exit_code, done.stopped) == (0, None), done
            readings.append(int(done.stdout))
            time.sleep(0.05)
    assert readings == sorted(readings), readings
    gaps = [b - a for a, b in zip(readings, readings[1:], strict=False)]
    # The host slept 50 ms between turns; the program's clock saw it pass.
    assert all(gap >= 50_000_000 for gap in gaps), gaps
