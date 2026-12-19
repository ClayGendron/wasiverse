"""Tests for run, run_async, limits, determinism, cancellation, packages, and fuel parity."""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import wasiverse
import wasiverse.tools
from wasiverse import _native
from wasiverse._session import _session_bounds
from wasiverse._types import _UNSET
from wasiverse._validate import _check_limits

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def test_lazy_import_does_not_load_native_extension() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, wasiverse; print('wasiverse._native' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "False"


def test_run_takes_the_program_first(artifacts_ready: Path) -> None:
    done = wasiverse.run("python", ["-c", "print(1 + 2)"])
    assert (done.exit_code, done.stdout) == (0, b"3\n"), done.stderr
    by_name = wasiverse.run(program="python", args=["-c", "print(4)"])
    assert by_name.stdout == b"4\n", by_name.stderr
    awaited = asyncio.run(wasiverse.run_async("python", ["-c", "print(5)"]))
    assert awaited.stdout == b"5\n", awaited.stderr


@pytest.mark.parametrize("program", [["-c", "pass"], ("-c", "pass"), b"python", None, 3, ""])
def test_a_program_that_is_not_a_name_is_refused_before_any_work(program: object) -> None:
    # The name is checked before the artifact search, so the error is the same whether or not a
    # Python set is staged.
    with pytest.raises(TypeError) as sync_error:
        wasiverse.run(program, ["-c", "pass"])  # type: ignore[arg-type]
    assert 'as in run("python", ["-c", "pass"])' in str(sync_error.value)
    with pytest.raises(TypeError) as async_error:
        asyncio.run(wasiverse.run_async(program, ["-c", "pass"]))  # type: ignore[arg-type]
    assert 'as in await run_async("python", ["-c", "pass"])' in str(async_error.value)


def test_the_argv_alone_is_refused_and_shows_the_program_first() -> None:
    with pytest.raises(TypeError) as error:
        wasiverse.run(["-c", "pass"])  # type: ignore[arg-type]
    assert str(error.value) == (
        'run() takes the program name first and its arguments second, as in run("python", '
        '["-c", "pass"]); got list'
    )


def test_packages_of_a_program_with_no_listing_are_refused_before_any_work() -> None:
    for name in ("jq", "node"):
        with pytest.raises(ValueError) as none_kept:
            wasiverse.packages(name)
        assert str(none_kept.value) == (
            f"{name!r} has no package listing; only 'python' has one today"
        )
    with pytest.raises(ValueError) as unknown:
        wasiverse.packages("nope")
    assert str(unknown.value).startswith("unknown name 'nope'; known names: ")
    assert ", python, python3, " in str(unknown.value)


@pytest.mark.parametrize("program", [None, b"python", ["python"]])
def test_packages_takes_the_program_name_as_a_str(program: object) -> None:
    with pytest.raises(TypeError) as error:
        wasiverse.packages(program)  # type: ignore[arg-type]
    assert str(error.value) == (
        f'packages() takes a program name, as in packages("python"); got {type(program).__name__}'
    )


def test_packages_with_no_program_names_the_missing_argument() -> None:
    with pytest.raises(TypeError, match="missing 1 required positional argument: 'program'"):
        wasiverse.packages()  # type: ignore[call-arg]


def test_packages_round_trip(artifacts_ready: Path) -> None:
    pkgs = wasiverse.packages("python")
    names = {p.name.lower() for p in pkgs}
    assert "numpy" in names
    assert "pandas" in names
    assert all(str(p) for p in pkgs)
    assert wasiverse.packages("python3") == pkgs
    assert wasiverse.Wasiverse().packages("python") == pkgs


def test_limits_are_given_on_each_call_and_nothing_changes_them_for_the_process() -> None:
    for name in ("set_defaults", "defaults", "Defaults"):
        assert not hasattr(wasiverse, name), name
        assert name not in wasiverse.__all__, name


def test_a_call_sends_only_the_limits_it_names() -> None:
    # Every entry (run, run_async, run_wasm, run_wasm_async, Session and the snapshot makers)
    # reads its limits through this one check. A limit the call omits is not sent, so the front
    # door fills it in; None is sent, and lifts the limit.
    assert _check_limits({}) == {}
    assert _check_limits({"max_fuel": None}) == {}
    given = _check_limits({"timeout_s": 10, "max_memory_bytes": 256 << 20, "max_open_files": 8})
    assert given == {"timeout_s": 10.0, "max_memory_bytes": 256 << 20, "max_open_files": 8}
    lifted = _check_limits({"timeout_s": None, "max_memory_bytes": None, "max_output_bytes": None})
    assert lifted == {"timeout_s": None, "max_memory_bytes": None, "max_output_bytes": None}
    every = {
        "max_fuel": 5,
        "timeout_s": 1.5,
        "max_memory_bytes": 1 << 20,
        "max_output_bytes": 0,
        "max_file_calls": 0,
        "max_tool_requests": 0,
        "max_host_call_bytes": 0,
        "max_tool_request_bytes": 0,
        "max_open_files": 1,
    }
    assert _check_limits(every) == every
    # A session's own bounds are sent the same way.
    unset = {"idle_timeout_s": _UNSET, "lifetime_s": _UNSET, "shutdown_timeout_s": _UNSET}
    assert _session_bounds(unset) == {}
    assert _session_bounds({**unset, "idle_timeout_s": None, "shutdown_timeout_s": 0}) == {
        "idle_timeout_s": None,
        "shutdown_timeout_s": 0.0,
    }


def test_the_python_library_holds_no_limit_of_its_own() -> None:
    # The numbers a call gets when it omits a limit are the front door's, written once in Rust.
    sources = sorted(Path(wasiverse.__file__).parent.glob("*.py"))
    assert len(sources) > 10
    for source in sources:
        held = re.findall(r"\bDEFAULT_\w+", source.read_text(encoding="utf-8"))
        assert held == [], (source.name, held)


RUN_LIMITS = {
    "max_memory_bytes": 1 << 30,
    "timeout_s": 60.0,
    "max_fuel": None,
    "max_output_bytes": 16 << 20,
    "max_file_calls": 10_000,
    "max_open_files": 1024,
    "max_host_call_bytes": 1 << 20,
    "max_tool_requests": 1000,
    "max_tool_request_bytes": 16 << 20,
}
SESSION_LIMITS = {
    **RUN_LIMITS,
    "idle_timeout_s": 900.0,
    "lifetime_s": None,
    "shutdown_timeout_s": 5.0,
}


@pytest.mark.parametrize("session", [False, True])
def test_the_binding_gives_the_front_door_each_limit_as_its_caller_left_it(session: bool) -> None:
    # What the front door is handed for a run and for a session, read back from the options the
    # binding builds. An omitted limit is the front door's own number, None lifts it, and a value
    # sets it, for each limit by itself.
    built_in = SESSION_LIMITS if session else RUN_LIMITS
    assert _native.native_settled_limits({}, session) == built_in
    for name in built_in:
        value = 7.0 if name.endswith("_s") else 7
        assert _native.native_settled_limits({name: value}, session) == {**built_in, name: value}
        if name != "shutdown_timeout_s":
            lifted = _native.native_settled_limits({name: None}, session)
            assert lifted == {**built_in, name: None}, name


def test_a_snapshots_deadline_is_the_one_its_caller_named() -> None:
    # Making a snapshot waits ten minutes when its caller names no deadline, and exactly what
    # the caller named otherwise, a session's own minute included.
    def settled(options: dict[str, object]) -> object:
        return _native.native_settled_limits(options, snapshot=True)["timeout_s"]

    assert settled({}) == 600.0
    assert settled({"timeout_s": 60.0}) == 60.0
    assert settled({"timeout_s": 5.0}) == 5.0
    assert settled({"timeout_s": None}) is None
    # A session's turns keep their own minute when none is named.
    assert _native.native_settled_limits({}, True)["timeout_s"] == 60.0


@wasiverse.tools.tool
def one() -> int:
    """Give one."""
    return 1


OPEN_PAST_THE_LIMIT = (
    "held = []\n"
    "try:\n"
    "    for _ in range(20):\n"
    "        held.append(open('/work/f.txt'))\n"
    "except OSError:\n"
    "    print('refused')\n"
    "print(len(held))\n"
    "for f in held:\n"
    "    f.close()\n"
)
CALL_PAST_THE_LIMIT = (
    "from host import tools\n"
    "made = 0\n"
    "try:\n"
    "    for _ in range(1100):\n"
    "        tools.one()\n"
    "        made += 1\n"
    "except Exception as e:\n"
    "    print(type(e).__name__)\n"
    "print(made)\n"
)
STAT_PAST_THE_LIMIT = "import os\nfor _ in range(12000):\n    os.stat('/work/f.txt')\n"


def test_omitted_file_and_tool_limits_hold_in_a_run_and_in_a_session(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    (tmp_path / "f.txt").write_text("x")
    given = {"grants": [wasiverse.Grant(tmp_path, "/work")], "tools": [one]}
    # The default number of open files is left to the check of what the binding hands over: how
    # many a program reaches also depends on how many the host lets one process hold. A small
    # limit of the caller's own is within any host's.
    few = wasiverse.run("python", ["-c", OPEN_PAST_THE_LIMIT], **given, max_open_files=8)
    assert few.stdout == b"refused\n8\n", few.stderr
    with wasiverse.open_session("python", **given, max_open_files=8) as session:
        assert session.run(OPEN_PAST_THE_LIMIT).stdout == b"refused\n8\n"
    called = wasiverse.run("python", ["-c", CALL_PAST_THE_LIMIT], **given)
    assert called.stdout == b"ToolBudgetExceeded\n999\n", called.stderr
    assert wasiverse.run("python", ["-c", STAT_PAST_THE_LIMIT], **given).stopped == (
        "out of file calls"
    )
    lifted = {"max_tool_requests": None, "max_file_calls": None}
    assert wasiverse.run("python", ["-c", CALL_PAST_THE_LIMIT], **given, **lifted).stdout == (
        b"1100\n"
    )
    assert wasiverse.run("python", ["-c", STAT_PAST_THE_LIMIT], **given, **lifted).exit_code == 0
    with wasiverse.open_session("python", **given) as session:
        assert session.run(CALL_PAST_THE_LIMIT).stdout == b"ToolBudgetExceeded\n999\n"
        printed = session.run("import sys; sys.stdout.write('x' * ((16 << 20) + 7))")
        assert len(printed.stdout) == 16 << 20 and "stdout" in printed.truncated
        assert session.run(STAT_PAST_THE_LIMIT).stopped == "out of file calls"
    with wasiverse.open_session("python", **given, **lifted) as session:
        assert session.run(CALL_PAST_THE_LIMIT).stdout == b"1100\n"
        assert session.run(STAT_PAST_THE_LIMIT).exit_code == 0


def test_omitted_output_host_request_and_memory_limits_hold_in_a_run(
    artifacts_ready: Path,
) -> None:
    printed = wasiverse.run(
        "python", ["-c", "import sys; sys.stdout.write('x' * ((16 << 20) + 7))"]
    )
    assert len(printed.stdout) == 16 << 20, printed.stderr
    assert "stdout" in printed.truncated
    door = wasiverse.run(
        "python",
        [
            "-c",
            "import _host\n"
            "assert len(_host.call(b'x' * (1 << 20))) == 1 << 20\n"
            "try:\n"
            "    _host.call(b'x' * ((1 << 20) + 1))\n"
            "except OSError:\n"
            "    print('refused')\n",
        ],
        on_host_call=lambda req: req,
    )
    assert (door.exit_code, door.stdout) == (0, b"refused\n"), door.stderr
    fits = wasiverse.run("python", ["-c", "b = bytearray(800 << 20); print(len(b) >> 20)"])
    assert fits.stdout == b"800\n", fits.stderr
    over = wasiverse.run("python", ["-c", "b = bytearray(1100 << 20)"])
    assert over.exit_code != 0 and b"MemoryError" in over.stderr, over.stderr


def test_run_basic_stdin_env_and_numpy(artifacts_ready: Path) -> None:
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import os, sys, numpy as np; "
            "data = sys.stdin.read().strip(); "
            "print(os.environ['GREET'], data, int(np.arange(10, dtype=np.int64).sum()))",
        ],
        env={"GREET": "hello"},
        stdin=b"world\n",
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stopped is None
    assert done.stdout.strip() == b"hello world 45"
    assert done.fuel_used is not None and done.fuel_used > 0


def test_run_limits_fuel_output_keep_and_memory(artifacts_ready: Path) -> None:
    zero_fuel = wasiverse.run("python", ["-c", "print(1)"], max_fuel=0)
    assert zero_fuel.exit_code is None
    assert zero_fuel.stopped == "out of fuel"
    assert zero_fuel.fuel_used == 0

    tight_fuel = wasiverse.run("python", ["-c", "while True: pass"], max_fuel=500_000)
    assert tight_fuel.exit_code is None
    assert tight_fuel.stopped == "out of fuel"
    assert tight_fuel.fuel_used is not None and tight_fuel.fuel_used <= 500_000

    head = wasiverse.run(
        "python",
        ["-c", "import sys; sys.stdout.write('A' * 200)"],
        max_output_bytes=32,
        output_keep="head",
    )
    assert head.exit_code == 0
    assert head.stdout == b"A" * 32
    assert "stdout" in head.truncated

    tail = wasiverse.run(
        "python",
        ["-c", "import sys; sys.stdout.write('0123456789' * 20)"],
        max_output_bytes=40,
        output_keep="tail",
    )
    assert tail.exit_code == 0
    assert tail.stdout.startswith(b"[160 bytes cut]\n")
    assert len(tail.stdout) == 40
    assert "stdout" in tail.truncated

    mem_cap = wasiverse.run(
        "python",
        ["-c", "x = bytearray(200 * 1024 * 1024)"],
        max_memory_bytes=128 * 1024 * 1024,
    )
    assert mem_cap.exit_code != 0 or mem_cap.stopped is not None


def test_determinism_replay_produces_identical_output_and_fuel(artifacts_ready: Path) -> None:
    det = wasiverse.Determinism.deterministic(bytes(range(32)))
    code = "import os, time; print(os.urandom(16).hex(), int(time.time()), time.monotonic_ns())"
    r1 = wasiverse.run("python", ["-c", code], determinism=det)
    r2 = wasiverse.run("python", ["-c", code], determinism=det)
    assert r1.exit_code == 0 and r2.exit_code == 0
    assert r1.stdout == r2.stdout
    assert r1.fuel_used == r2.fuel_used


def test_a_virtual_clock_does_not_date_files(artifacts_ready: Path) -> None:
    """A virtual clock is what the program reads as the time. A file's times stay the host's
    unless file details are normalized, and then every file shows one fixed time."""
    start_s = 1_767_225_600
    code = (
        "import os, time\n"
        "open('/tmp/f', 'w').write('x')\n"
        "made = os.stat('/tmp/f').st_mtime\n"
        "os.utime('/tmp/f')\n"
        "stamped = os.stat('/tmp/f').st_mtime\n"
        "os.utime('/tmp/f', (5, 7))\n"
        "print(int(time.time()), int(made), int(stamped), int(os.stat('/tmp/f').st_mtime))\n"
    )

    def times(**fields: Any) -> list[int]:
        det = wasiverse.Determinism(
            seed=bytes(32), realtime_start_ns=start_s * 10**9, monotonic_start_ns=0, **fields
        )
        done = wasiverse.run("python", ["-c", code], root=True, determinism=det)
        assert done.exit_code == 0, done.stderr
        return [int(n) for n in done.stdout.split()]

    before = int(time.time())
    clock, made, stamped, given = times()
    after = int(time.time())
    assert clock == start_s
    assert before - 2 <= made <= after + 2
    assert before - 2 <= stamped <= after + 2
    assert given == 7

    assert times(normalize_filestat=True) == [start_s] * 4


def test_cancel_event_pre_set_and_mid_loop(artifacts_ready: Path) -> None:
    ev = threading.Event()
    ev.set()
    pre_cancelled = wasiverse.run("python", ["-c", "print('never')"], cancel=ev)
    assert pre_cancelled.exit_code is None
    assert pre_cancelled.stopped == "cancelled"

    mid_ev = threading.Event()
    started = threading.Event()

    def _host_trigger(frame: bytes) -> bytes:
        started.set()
        mid_ev.set()
        return b"ok"

    mid = wasiverse.run(
        "python",
        [
            "-c",
            "import _host; _host.call(b'go');\nwhile True:\n    pass\n",
        ],
        on_host_call=_host_trigger,
        cancel=mid_ev,
    )
    assert started.is_set()
    assert mid.exit_code is None
    assert mid.stopped == "cancelled"


def test_run_async_concurrency_executor_and_cancelled_error_draining(artifacts_ready: Path) -> None:
    async def _scenario() -> None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as custom_pool:
            results = await asyncio.gather(
                *[
                    wasiverse.run_async("python", ["-c", f"print({i} * 10)"], executor=custom_pool)
                    for i in range(4)
                ]
            )
        assert [r.stdout.strip() for r in results] == [b"0", b"10", b"20", b"30"]

        # Start an infinite loop under run_async, wait until host door signals guest entered loop,
        # cancel the asyncio task, verify CancelledError drains cleanly and releases the pool slot.
        entered = threading.Event()

        def _signal_started(_frame: bytes) -> bytes:
            entered.set()
            return b"ok"

        task = asyncio.create_task(
            wasiverse.run_async(
                "python",
                ["-c", "import _host; _host.call(b'hi');\nwhile True:\n    pass\n"],
                on_host_call=_signal_started,
            )
        )
        while not entered.is_set():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Subsequent run must succeed immediately, proving the slot & guard were released.
        after = await wasiverse.run_async("python", ["-c", "print('recovered')"])
        assert after.exit_code == 0
        assert after.stdout.strip() == b"recovered"

    asyncio.run(_scenario())


def test_fuel_parity_within_two_percent_against_wasi_python(artifacts_ready: Path) -> None:
    import wasi_python

    code = "import numpy as np; print(int(np.arange(10000, dtype=np.int64).sum()))"
    wv = wasiverse.run("python", ["-c", code], max_fuel=5_000_000_000)
    wp = wasi_python.run(["-c", code], fuel=5_000_000_000)
    assert wv.exit_code == 0, wv.stderr.decode("utf-8", "replace")
    assert wp.exit_code == 0, wp.stderr.decode("utf-8", "replace")
    assert wv.stdout == wp.stdout
    assert wv.fuel_used is not None and wp.fuel_used is not None
    rel_diff = abs(wv.fuel_used - wp.fuel_used) / wp.fuel_used
    assert rel_diff <= 0.02, (
        f"fuel parity drifted {rel_diff:.4%}: wasiverse={wv.fuel_used}, wasi_python={wp.fuel_used}"
    )
