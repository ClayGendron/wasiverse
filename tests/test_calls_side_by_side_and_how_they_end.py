"""Calls made side by side each get their own result; a call ends as its caller says, by a
cancel event, a deadline, a cancelled task or Ctrl-C, whether the program computes, sleeps or
waits in the host door; and the process around the calls exits and forks cleanly.

A check whose defect would make a call run for ever, or would end the whole process, runs its
calls in a child process with a fail-safe timeout of 120 s, which is not a timing."""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _process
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


def test_a_runs_end_leaves_pythons_other_threads_free(artifacts_ready: Path) -> None:
    """The run's private folder is removed as the run ends, here with 6,000 files in it. Another
    thread goes on all along: it never waits for half of the time the end takes."""
    script = """
import _host
for i in range(6000):
    open(f"/tmp/{i}", "w").close()
_host.call(b"done")
"""
    ended, waits = threading.Event(), []

    def beat() -> None:
        last = time.perf_counter()
        while not ended.is_set():
            time.sleep(0.001)
            now = time.perf_counter()
            waits.append((now - last, now))
            last = now

    begun = 0.0

    def last_call(_: bytes) -> bytes:
        nonlocal begun
        begun = time.perf_counter()
        return b""

    other = threading.Thread(target=beat)
    other.start()
    try:
        done = wasiverse.run(
            "python", ["-c", script], root=True, max_file_calls=100_000, on_host_call=last_call
        )
        took = time.perf_counter() - begun
    finally:
        ended.set()
        other.join()
    assert (done.exit_code, done.stderr) == (0, b"")
    assert max(wait for wait, at in waits if at > begun) < took / 2


def test_a_short_async_call_ends_beside_long_ones_that_hold_every_place(
    artifacts_ready: Path,
) -> None:
    """A program that has run for a while leaves its place to the next. So a short call ends while
    as many programs as the process has places compute to their time limits."""
    places = min(8, os.cpu_count() or 1)

    async def main() -> tuple[bytes, int, list[Any]]:
        await wasiverse.run_async("python", ["-c", "pass"])
        loops = [
            asyncio.create_task(
                wasiverse.run_async("python", ["-c", "while True: pass"], timeout_s=20)
            )
            for _ in range(places)
        ]
        await asyncio.sleep(0.3)
        quick = await wasiverse.run_async("python", ["-c", "print('quick')"])
        still_ran = sum(not loop.done() for loop in loops)
        for loop in loops:
            loop.cancel()
        return quick.stdout, still_ran, await asyncio.gather(*loops, return_exceptions=True)

    output, still_ran, ended = asyncio.run(main())
    assert (output, still_ran) == (b"quick\n", places)
    assert all(isinstance(end, asyncio.CancelledError) for end in ended), ended


async def _hold_every_thread(
    pool: concurrent.futures.Executor, timeout_s: float
) -> list[asyncio.Task[wasiverse.Completed]]:
    """Two programs that compute for `timeout_s` seconds on `pool`, which has one place, once both
    run. No other call starts on it while they do."""
    arrived: list[Any] = []
    both = asyncio.Barrier(3)
    loops = [
        asyncio.create_task(
            wasiverse.run_async(
                "python",
                ["-c", "print(1, flush=True)\nwhile True: pass"],
                timeout_s=timeout_s,
                on_output=lambda _: arrived.append(asyncio.create_task(both.wait())),
                executor=pool,
            )
        )
        for _ in range(2)
    ]
    await asyncio.wait_for(both.wait(), 15)
    return loops


async def _end(loops: list[asyncio.Task[wasiverse.Completed]]) -> int:
    """Cancel those of `loops` that still run, and say how many did."""
    still_ran = sum(not loop.done() for loop in loops)
    for loop in loops:
        loop.cancel()
    await asyncio.gather(*loops, return_exceptions=True)
    return still_ran


@pytest.mark.parametrize("ends", ["task", "session", "session, as the pool is held"])
def test_a_call_that_waits_to_start_ends_at_once_when_it_is_stopped(
    artifacts_ready: Path, ends: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that is cancelled, or whose session is closed, as it waits for a thread ends at
    once, though programs that compute to their time limits hold every thread. So a timeout
    around a call bounds it. A signal's handler can close a session on a thread that is inside
    the pool, so a close waits for nothing of the pool's."""
    pool = _process._Workers(1)
    monkeypatch.setattr(_process.process(), "_executor", pool)

    async def main() -> tuple[float, int]:
        await wasiverse.run_async("python", ["-c", "pass"])
        with wasiverse.open_session("python") as session:
            loops = await _hold_every_thread(pool, 20)
            if ends == "task":
                waits = asyncio.create_task(wasiverse.run_async("python", ["-c", "print(1)"]))
            else:
                waits = asyncio.create_task(session.run_async("print(1)"))
            await asyncio.sleep(0.1)
            assert not waits.done()
            begun = time.monotonic()
            if ends == "task":
                waits.cancel()
            elif ends == "session":
                session.close()
            else:
                with pool._lock:
                    closes = threading.Thread(target=session.close)
                    closes.start()
                    closes.join(5)
                    assert not closes.is_alive(), "the close waits for the pool"
            with pytest.raises((asyncio.CancelledError, wasiverse.SessionEnded)) as raised:
                await waits
            took = time.monotonic() - begun
        assert raised.type is (asyncio.CancelledError if ends == "task" else wasiverse.SessionEnded)
        return took, await _end(loops)

    try:
        took, still_ran = asyncio.run(main())
    finally:
        pool.shutdown()
    assert still_ran == 2
    assert took < 3, took


@pytest.mark.parametrize("waits_for", ["sleep", "tool"])
def test_a_call_under_way_goes_on_while_long_ones_hold_every_thread(
    artifacts_ready: Path, waits_for: str
) -> None:
    """A program that wakes from a sleep, or whose tool answers, goes on at once, though programs
    that compute for longer than its time limit hold every thread. Its limit runs, so it would be
    stopped behind them."""
    code = {
        "sleep": "import time\nprint(1, flush=True)\ntime.sleep(1)\nprint(2)",
        "tool": "from host import tools\ntools.ask()\nprint(2)",
    }[waits_for]
    pool = _process._Workers(1)

    async def main() -> tuple[wasiverse.Completed, int]:
        under_way, answer = asyncio.Event(), asyncio.Event()

        @tool
        async def ask() -> int:
            under_way.set()
            await answer.wait()
            return 1

        call = asyncio.create_task(
            wasiverse.run_async(
                "python",
                ["-c", code],
                timeout_s=10,
                tools=[ask] if waits_for == "tool" else None,
                on_output=lambda _: under_way.set(),
                executor=pool,
            )
        )
        await asyncio.wait_for(under_way.wait(), 30)
        loops = await _hold_every_thread(pool, 20)
        answer.set()
        done = await call
        return done, await _end(loops)

    try:
        done, still_ran = asyncio.run(main())
    finally:
        pool.shutdown()
    assert (done.exit_code, done.stopped, still_ran) == (0, None, 2)


def test_a_turns_time_limit_runs_from_its_first_step(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait for a thread is no part of a turn's time limit, as it is none of a run's. A turn
    stopped for time ends its session, and a busy server would lose sessions that did nothing."""
    pool = _process._Workers(1)
    monkeypatch.setattr(_process.process(), "_executor", pool)

    async def main() -> list[wasiverse.Completed]:
        await wasiverse.run_async("python", ["-c", "pass"])
        with wasiverse.open_session("python") as session:
            loops = await _hold_every_thread(pool, 3)
            turn = await session.run_async("print(1)", timeout_s=1)
            again = await session.run_async("print(2)", timeout_s=1)
            return [turn, again, *await asyncio.gather(*loops)]

    try:
        turn, again, *loops = asyncio.run(main())
    finally:
        pool.shutdown()
    assert [loop.stopped for loop in loops] == ["timeout"] * 2
    assert [(t.stdout, t.stopped) for t in (turn, again)] == [(b"1\n", None), (b"2\n", None)]


@pytest.mark.parametrize("order", ["close first", "cancel first"])
def test_a_cancelled_turn_raises_the_cancel_though_its_session_closes(
    artifacts_ready: Path, order: str
) -> None:
    """A task cancelled as its turn sleeps gets `CancelledError`, and no error of the session that
    was closed beside it. A task group or a timeout around the turn rests on that."""

    async def main() -> bool:
        began = asyncio.Event()
        session = wasiverse.open_session("python")
        code = "import time\nprint(1, flush=True)\ntime.sleep(20)"
        turn = asyncio.create_task(session.run_async(code, on_output=lambda _: began.set()))
        await asyncio.wait_for(began.wait(), 30)
        await asyncio.sleep(0.2)
        both = [session.close, turn.cancel]
        for do in both if order == "close first" else reversed(both):
            do()
        with pytest.raises(asyncio.CancelledError):
            await turn
        return turn.cancelled()

    assert asyncio.run(main())


def test_short_jobs_run_no_more_at_once_than_there_are_places() -> None:
    """The threads of async calls run as many short jobs at once as there are places, and as many
    again when those run for long. Each job's result, or its error, is its own future's, and one
    cancelled as it waits never runs."""
    workers = _process._Workers(2)
    small = range(1, 61)
    count = threading.Lock()
    at_once: set[int] = set()
    seen: list[tuple[int, float]] = []

    def job(n: int, *, takes: float) -> int:
        began = time.monotonic()
        with count:
            at_once.add(n)
            now = len(at_once)
        time.sleep(takes)
        with count:
            at_once.discard(n)
            seen.append((now, time.monotonic() - began))
        return 100 // n

    # A machine too busy to run a job may hold it up for long, as it runs or before it begins, and
    # it leaves its place then. So one try of several is enough.
    for _ in range(5):
        seen.clear()
        jobs = [workers.submit(job, n, takes=0.002) for n in small]
        assert [j.result(30) for j in jobs] == [100 // n for n in small]
        if max(took for _, took in seen) > 0.01 or max(now for now, _ in seen) == 2:
            break
    else:
        pytest.fail(f"more short jobs ran at once than there are places: {seen}")
    seen.clear()
    jobs = [workers.submit(job, n, takes=0.3) for n in range(1, 7)]
    time.sleep(0.15)
    assert jobs[5].cancel() and not jobs[3].cancel()
    assert [j.result(30) for j in jobs[:5]] == [100, 50, 33, 25, 20]
    assert (len(seen), max(now for now, _ in seen)) == (5, 4), seen
    with pytest.raises(ZeroDivisionError):
        workers.submit(job, 0, takes=0).result(30)
    workers.shutdown()
    with pytest.raises(RuntimeError):
        workers.submit(job, 1, takes=0)


def test_the_threads_there_are_do_all_jobs_when_the_system_starts_no_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job is taken in while a thread is there to do it, and refused with the system's own error
    when none is. A stopped call's job is done once and before the others, and the pool then
    starts threads again as before."""
    refuses = False
    start = threading.Thread.start

    def may_start(thread: threading.Thread) -> None:
        if refuses:
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", may_start)
    workers = _process._Workers(1)
    refuses = True
    with pytest.raises(RuntimeError, match="can't start new thread"):
        workers.submit(time.sleep, 0)
    refuses = False
    began, go_on = threading.Event(), threading.Event()
    done: list[str] = []

    def hold() -> None:
        began.set()
        go_on.wait(30)

    class Call:
        def __init__(self, name: str) -> None:
            self.name = name

        def step(self) -> None:
            done.append(self.name)

    first = workers.submit(hold)
    assert began.wait(30)
    refuses = True
    calls = [Call(name) for name in ("one", "two", "stopped")]
    jobs = [workers.submit(call.step) for call in calls]
    workers.hurry(calls[2].step)
    workers.hurry(calls[2].step)
    assert done == []
    go_on.set()
    assert [job.result(30) for job in [first, *jobs]] == [None] * 4
    assert done == ["stopped", "one", "two"]
    refuses = False
    # Both of two long jobs run at once, so no thread was lost.
    both = threading.Barrier(2, timeout=30)
    assert len({job.result(30) for job in [workers.submit(both.wait) for _ in range(2)]}) == 2
    workers.shutdown()


def test_a_short_job_has_a_thread_after_the_system_refused_some(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Threads were refused while one was at work. A short job still gets one beside two long
    ones, so none is counted that never came."""
    refuses = 0
    start = threading.Thread.start

    def may_start(thread: threading.Thread) -> None:
        nonlocal refuses
        if refuses:
            refuses -= 1
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", may_start)
    workers = _process._Workers(2)
    began, go_on, long = threading.Event(), threading.Event(), threading.Event()

    def hold() -> None:
        began.set()
        go_on.wait(30)

    first = workers.submit(hold)
    assert began.wait(30)
    refuses = 2
    taken = [workers.submit(int, "1") for _ in range(2)]
    assert refuses == 0
    go_on.set()
    assert [job.result(30) for job in (first, *taken)] == [None, 1, 1]
    longs = [workers.submit(long.wait, 60) for _ in range(2)]
    try:
        assert workers.submit(int, "7").result(20) == 7
    finally:
        long.set()
    assert [job.result(30) for job in longs] == [True, True]
    workers.shutdown()


def test_the_threads_of_a_burst_end_when_it_is_over() -> None:
    """Many jobs that run for long at once each have a thread. The threads end once the jobs are
    done, but for one still at work, and a shutdown waits for that one."""
    before = threading.active_count()
    workers = _process._Workers(2)
    go_on, last = threading.Event(), threading.Event()
    burst = [workers.submit_at(_process.Stage.GOES_ON, go_on.wait, 60) for _ in range(40)]
    held = workers.submit_at(_process.Stage.GOES_ON, last.wait, 60)
    until = time.monotonic() + 30
    while threading.active_count() < before + 41:
        assert time.monotonic() < until, threading.active_count() - before
        time.sleep(0.01)
    go_on.set()
    assert all(job.result(30) for job in burst)
    while threading.active_count() > before + 7:
        assert time.monotonic() < until, threading.active_count() - before
        time.sleep(0.01)
    assert not held.done()
    assert workers.submit(int, "7").result(30) == 7
    ends = threading.Thread(target=workers.shutdown)
    ends.start()
    ends.join(0.3)
    assert ends.is_alive(), "the shutdown left a job at work"
    last.set()
    ends.join(30)
    assert not ends.is_alive() and held.result(0)


def test_an_interrupt_as_a_stopped_calls_job_moves_loses_no_job() -> None:
    """Ctrl-C can land as the job goes from one line to another. It is in a line then, and it
    runs once."""
    interrupts = [False]

    class Line(collections.deque[Any]):
        def append(self, job: Any) -> None:
            super().append(job)
            self.moved()

        def remove(self, job: Any) -> None:
            super().remove(job)
            self.moved()

        def moved(self) -> None:
            if interrupts[0]:
                interrupts[0] = False
                raise KeyboardInterrupt

    ran: list[int] = []

    class Call:
        def step(self) -> None:
            ran.append(1)

    workers = _process._Workers(1)
    both_run = threading.Barrier(3, timeout=30)
    go_on = threading.Event()

    def hold() -> None:
        both_run.wait()
        go_on.wait(30)

    holds = [workers.submit(hold) for _ in range(2)]
    both_run.wait()
    workers._starting, workers._ending = Line(), Line()
    call = Call()
    waits = workers.submit(call.step)
    interrupts[0] = True
    with pytest.raises(KeyboardInterrupt):
        workers.hurry(call.step)
    workers.hurry(call.step)
    try:
        waits.result(20)
    finally:
        go_on.set()
    assert [hold.result(30) for hold in holds] == [None, None]
    assert workers.submit(int, "7").result(30) == 7
    workers.shutdown()
    assert ran == [1]


def test_jobs_that_wait_as_no_more_threads_start_are_all_ended() -> None:
    """Python starts no more threads for an executor as it exits. The jobs taken in before then
    all run on the threads there are, and a shutdown that cancels leaves none waiting."""
    for cancels in (False, True):
        workers = _process._Workers(2)
        both_run = threading.Barrier(3, timeout=30)
        go_on = threading.Event()

        def hold(both_run: threading.Barrier = both_run, go_on: threading.Event = go_on) -> None:
            both_run.wait()
            go_on.wait(30)

        first = [workers.submit(hold) for _ in range(2)]
        both_run.wait()
        # Each runs for so long that it leaves its place, and a thread more is asked for.
        waiting = [workers.submit(time.sleep, 0.03) for _ in range(12)]
        workers.shutdown(wait=False, cancel_futures=cancels)
        go_on.set()
        ended = concurrent.futures.wait([*first, *waiting], timeout=30)
        assert not ended.not_done, (cancels, len(ended.not_done))
        assert [job.cancelled() for job in waiting] == [cancels] * 12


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


def test_a_call_that_ended_waits_for_no_watcher_and_is_cancelled_by_none(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread watches `cancel` while a call runs. The call returns without waiting for it to wake,
    and an event set after a turn does not end the session's next one."""
    waited: list[str] = []
    join = threading.Thread.join

    def joined(thread: threading.Thread, timeout: float | None = None) -> None:
        waited.append(thread.name)
        join(thread, timeout)

    monkeypatch.setattr(threading.Thread, "join", joined)
    with wasiverse.open_session("python") as session:
        for turn in range(5):
            event = threading.Event()
            assert session.run(f"print({turn})", cancel=event).stdout == b"%d\n" % turn
            event.set()
            assert session.run("print('next')").stdout == b"next\n"
    assert "wasiverse-cancel-bridge" not in waited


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


AT_EXIT_AS_CALLS_START_ON_A_DAEMON_THREAD = r"""
import asyncio, sys, threading, time
import wasiverse

loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
if sys.argv[1] == "run":
    for _ in range(2):
        call = wasiverse.run_async("python", ["-c", "while True: pass"], timeout_s=None)
        asyncio.run_coroutine_threadsafe(call, loop)
else:
    session = wasiverse.open_session("python")
    turn = session.run_async("while True: pass", timeout_s=None)
    asyncio.run_coroutine_threadsafe(turn, loop)
# Long enough for the calls to be under way, and too short for them to end.
time.sleep(0.3)
print("exiting")
"""


@pytest.mark.parametrize("call", ["run", "session"])
def test_the_process_exits_as_async_calls_start_on_a_daemon_thread(
    artifacts_ready: Path, call: str
) -> None:
    """The main thread ends as calls on a daemon thread's loop get under way. Python
    waits for no daemon thread, so wasiverse ends the calls before Python shuts down, and the
    process exits 0 every time."""
    for _ in range(6):
        assert _child(AT_EXIT_AS_CALLS_START_ON_A_DAEMON_THREAD, call) == ["exiting"]


AT_EXIT_WHILE_A_DAEMON_THREAD_STREAMS = r"""
import asyncio, sys, threading
import wasiverse

started = threading.Event()
ended = []


def seen(chunk):
    started.set()


async def main():
    if sys.argv[1] == "run":
        call = wasiverse.run_async(
            "python", ["-u", "-c", "while True: print('x' * 64)"],
            on_output=seen, timeout_s=None, max_output_bytes=None,
        )
    else:
        session = wasiverse.open_session("python")
        call = session.run_async(
            "while True: print('x' * 64, flush=True)",
            on_output=seen, timeout_s=None, max_output_bytes=None,
        )
    ended.append((await call).stopped)


loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
asyncio.run_coroutine_threadsafe(main(), loop)
started.wait(120)
print("exiting", flush=True)
import atexit
atexit.register(lambda: print(ended, flush=True))
"""


@pytest.mark.parametrize("call", ["run", "session"])
def test_a_streaming_call_on_a_daemon_thread_ends_cancelled_before_python_shuts_down(
    artifacts_ready: Path, call: str
) -> None:
    """A call on a daemon thread is stopped as the main thread ends, and the exit waits for it:
    by the time Python runs its exit handlers the call has ended as cancelled."""
    for _ in range(4):
        out = _child(AT_EXIT_WHILE_A_DAEMON_THREAD_STREAMS, call)
        assert out == ["exiting", "['cancelled']"]


AT_EXIT_WITH_A_BLOCKING_CALL_ON_A_DAEMON_THREAD = r"""
import atexit, sys, threading, time

kind = sys.argv[1]
ended = []


def look():
    # A stopped call notes its ending just after wasiverse has let it go.
    until = time.monotonic() + 5
    while kind in ("run", "turn", "tool", "waiting tool") and not ended:
        if time.monotonic() > until:
            break
        time.sleep(0.01)
    print(ended, flush=True)


# Handlers run last first, so this one runs once wasiverse's own has.
atexit.register(look)

import wasiverse
from wasiverse import Mount, Stat
from wasiverse.tools import tool

inside = threading.Event()
LOOP = "while True: print('x' * 64, flush=True)"
NO_LIMITS = {"timeout_s": None, "max_output_bytes": None}


def seen(chunk):
    inside.set()


def host(frame):
    inside.set()
    if kind == "snapshot and a host that sleeps":
        time.sleep(0.002)
    elif kind == "snapshot and a host that computes":
        until = time.perf_counter() + 0.02
        while time.perf_counter() < until:
            pass
    return b""


class Slow:
    # Each call takes a millisecond with Python's lock released.

    def stat(self, path):
        time.sleep(0.001)
        return Stat("dir") if path == "/" else Stat("file", size=2)

    def list(self, path):
        return [("a", "file")]

    def read(self, path):
        inside.set()
        time.sleep(0.001)
        return b"hi"


@tool
def nested() -> int:
    "Run a program inside a tool."
    ended.append(wasiverse.run("python", ["-c", LOOP], on_output=seen, **NO_LIMITS).stopped)
    return 1


@tool
def asleep() -> int:
    "Wait for something that never comes."
    inside.set()
    threading.Event().wait()


def work():
    if kind == "run":
        ended.append(wasiverse.run("python", ["-c", LOOP], on_output=seen, **NO_LIMITS).stopped)
    elif kind == "turn":
        session = wasiverse.open_session("python")
        ended.append(session.run(LOOP, on_output=seen, **NO_LIMITS).stopped)
    elif kind == "tool":
        code = "from host import tools; tools.nested()"
        wasiverse.run("python", ["-c", code], tools=[nested], timeout_s=None)
    elif kind == "waiting tool":
        code = "from host import tools; tools.asleep()"
        ended.append(wasiverse.run("python", ["-c", code], tools=[asleep], timeout_s=None).stopped)
    elif kind == "snapshot and a mount":
        code = "while True: open('/m/a').read()"
        mounts = [Mount(Slow(), "/m")]
        wasiverse.make_snapshot("python", code, mounts=mounts, timeout_s=None, max_file_calls=None)
    elif kind.startswith("snapshot"):
        code = "import _host\nwhile True: _host.call(b'x')"
        wasiverse.make_snapshot("python", code, on_host_call=host, timeout_s=None)
    else:
        while True:
            with wasiverse.open_session("python") as session:
                session.run("1")
                inside.set()


threading.Thread(target=work, daemon=True).start()
inside.wait(120)
print("exiting", flush=True)
"""


@pytest.mark.parametrize(
    "kind",
    [
        "run",
        "turn",
        "tool",
        "waiting tool",
        "sessions",
        "snapshot",
        "snapshot and a host that sleeps",
        "snapshot and a host that computes",
        "snapshot and a mount",
    ],
)
def test_a_blocking_call_on_a_daemon_thread_does_not_spoil_the_exit(
    artifacts_ready: Path, kind: str
) -> None:
    """Python abandons a daemon thread where it next takes Python's lock, which can be inside
    wasiverse, or inside the caller's code with wasiverse's below it. The process still exits 0
    each time. A run or a turn is stopped first, and has ended as cancelled once wasiverse's
    exit handler has run. So has a run whose tool never returns."""
    stopped = "[]" if kind.startswith("snapshot") or kind == "sessions" else "['cancelled']"
    for _ in range(6):
        assert _child(AT_EXIT_WITH_A_BLOCKING_CALL_ON_A_DAEMON_THREAD, kind) == ["exiting", stopped]


A_BLOCKING_CALL_THAT_OUTLIVES_THE_MAIN_THREAD = r"""
import sys, threading
import wasiverse
from wasiverse.tools import tool

inside = threading.Event()


def calls():
    code = "import time; print('up', flush=True); time.sleep(1); print('down')"
    done = wasiverse.run("python", ["-c", code], on_output=lambda chunk: inside.set())
    print(done.stopped, done.stdout.split(), flush=True)
    # Python marks the main thread as ended once it has run the hooks of its exit.
    threading.main_thread().join()
    print(wasiverse.run("python", ["-c", "print('next')"]).stdout.split(), flush=True)


@tool
def nested() -> int:
    "Make the calls inside a tool."
    calls()
    return 1


def in_a_tool():
    code = "from host import tools; tools.nested()"
    print(wasiverse.run("python", ["-c", code], tools=[nested]).stopped, flush=True)


threading.Thread(target=calls if sys.argv[1] == "thread" else in_a_tool).start()
inside.wait(120)
print("exiting", flush=True)
"""


@pytest.mark.parametrize("where", ["thread", "tool"])
def test_a_blocking_call_on_a_thread_python_waits_for_outlives_the_main_thread(
    artifacts_ready: Path, where: str
) -> None:
    """Python waits for a thread that is no daemon, so its call is not stopped as the main
    thread ends, and it can make another. A tool has a daemon thread of its own, but the call
    it answers waits for it, so a call inside it goes on as well."""
    ended = ["exiting", "None [b'up', b'down']", "[b'next']"]
    if where == "tool":
        ended.append("None")
    assert _child(A_BLOCKING_CALL_THAT_OUTLIVES_THE_MAIN_THREAD, where) == ended


A_TOOL_ITS_RUN_GAVE_UP_ON = r"""
import atexit, threading

ended = []
done = threading.Event()
atexit.register(lambda: print(done.wait(5), ended, flush=True))

import wasiverse
from wasiverse.tools import tool


@tool
def nested() -> int:
    "Run a program that never ends."
    ended.append(wasiverse.run("python", ["-c", "while True: pass"], timeout_s=None).stopped)
    done.set()
    return 1


# The tool is answered as timed out just before the time limit, and the program then goes on to it.
code = "from host import tools\ntry: tools.nested()\nexcept TimeoutError:\n while True: pass"
print(wasiverse.run("python", ["-c", code], tools=[nested], timeout_s=2).stopped, flush=True)
"""


def test_a_call_inside_a_tool_its_run_gave_up_on_ends_cancelled(artifacts_ready: Path) -> None:
    """The run no longer waits for the tool, so nothing but the exit stops the call inside."""
    assert _child(A_TOOL_ITS_RUN_GAVE_UP_ON) == ["timeout", "True ['cancelled']"]


A_SERVER_THAT_OUTLIVES_THE_MAIN_THREAD = r"""
import queue, threading
import wasiverse

asked, answered = queue.Queue(), queue.Queue()
up = threading.Event()


def handler():
    # Made once and under way as the main thread ends, then again for each request.
    code = "import time; print('up', flush=True); time.sleep(1); print('down')"
    done = wasiverse.run("python", ["-c", code], on_output=lambda chunk: up.set())
    answered.put((done.stopped, done.stdout.split()))
    session = wasiverse.open_session("python")
    while True:
        name = asked.get()
        try:
            answered.put(wasiverse.run("python", ["-c", f"print('{name}')"]).stdout.split())
            answered.put(session.run(f"print('{name} in a session')").stdout.decode().strip())
        except RuntimeError as e:
            answered.put(f"RuntimeError: {e}")


def serve():
    threading.Thread(target=handler, daemon=True).start()
    threading.main_thread().join()
    print(answered.get(timeout=60), flush=True)
    asked.put("next")
    print(answered.get(timeout=60), flush=True)
    print(answered.get(timeout=60), flush=True)


threading.Thread(target=serve).start()
up.wait(120)
print("main ends", flush=True)
"""


def test_a_server_whose_main_thread_has_ended_still_makes_calls_on_daemon_threads(
    artifacts_ready: Path,
) -> None:
    """Python lives for as long as a thread it waits for does, and a server on one can have a
    daemon thread for each request. The end of the main thread stops none of their blocking
    calls and refuses none."""
    assert _child(A_SERVER_THAT_OUTLIVES_THE_MAIN_THREAD) == [
        "main ends",
        "(None, [b'up', b'down'])",
        "[b'next']",
        "next in a session",
    ]


A_PROVIDER_STILL_CALLED_AFTER_THE_WAIT = r"""
import threading, time
import wasiverse
from wasiverse import Mount, Stat

inside = threading.Event()


class Slow:
    def stat(self, path):
        inside.set()
        time.sleep(0.01)
        return Stat("dir")

    def list(self, path):
        return []

    def read(self, path):
        raise FileNotFoundError(path)


def opens():
    # Each folder on the way is asked about, so the opening outlasts the exit's wait.
    deep = "/m" + "/d" * 60
    while True:
        wasiverse.open_session("python", mounts=[Mount(Slow(), "/m")], cwd=deep).close()


threading.Thread(target=opens, daemon=True).start()
inside.wait(60)
print("exiting", flush=True)
"""


def test_no_code_of_the_callers_starts_on_a_thread_python_is_about_to_end(
    artifacts_ready: Path,
) -> None:
    """Sessions that open and close on a daemon thread, one after another, call a mount all the
    while. The exit lets the call under way end and starts no other, so the process exits 0."""
    for _ in range(3):
        assert _child(A_PROVIDER_STILL_CALLED_AFTER_THE_WAIT) == ["exiting"]


def test_a_run_whose_watcher_cannot_start_leaves_nothing_behind(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the system's limit of threads the watcher of a cancel event cannot start. The call
    raises, and the process keeps no hold of the run."""
    from wasiverse._process import process

    start = threading.Thread.start

    def refuses(thread: threading.Thread) -> None:
        if thread.name == "wasiverse-cancel-bridge":
            raise RuntimeError("can't start new thread")
        start(thread)

    raised: list[str] = []

    def call() -> None:
        try:
            wasiverse.run("python", ["-c", "1"], cancel=threading.Event())
        except RuntimeError as e:
            raised.append(str(e))

    before = set(process()._unwaited_runs)
    monkeypatch.setattr(threading.Thread, "start", refuses)
    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(60)
    assert raised == ["can't start new thread"]
    assert process()._unwaited_runs == before


A_CALL_BEGUN_ON_A_DAEMON_THREAD_AS_PYTHON_EXITS = r"""
import asyncio, sys, threading
import wasiverse
from wasiverse._process import process


async def call():
    feed = wasiverse.OutputFeed()
    try:
        await wasiverse.run_async("python", ["-c", "pass"], on_output=feed)
        print("ran")
    except RuntimeError as e:
        print("RuntimeError:", e)
    # The feed of a call that never ran has ended, so following it returns.
    never = asyncio.get_running_loop().create_future()
    async for _ in feed.follow(never):
        pass


def late():
    asyncio.run(asyncio.wait_for(call(), 60))


def blocking():
    try:
        wasiverse.run("python", ["-c", "pass"])
        print("ran")
    except RuntimeError as e:
        print("RuntimeError:", e)


if sys.argv[2] == "async":
    # What Python calls as the main thread ends.
    process().stop_async_runs()
else:
    # What Python calls once every thread it waits for has ended.
    process().shutdown_all()
    late = blocking
thread = threading.Thread(target=late, daemon=sys.argv[1] == "daemon")
thread.start()
thread.join()
"""


@pytest.mark.parametrize("call", ["async", "blocking"])
def test_a_call_begun_on_a_daemon_thread_as_python_exits_is_refused(
    artifacts_ready: Path, call: str
) -> None:
    """Python could end a daemon thread inside a new call, so the call is refused, an async one
    from the main thread's end on. A thread Python waits for still gets its call."""
    assert _child(A_CALL_BEGUN_ON_A_DAEMON_THREAD_AS_PYTHON_EXITS, "daemon", call) == [
        "RuntimeError: cannot start a call on a daemon thread as Python exits"
    ]
    assert _child(A_CALL_BEGUN_ON_A_DAEMON_THREAD_AS_PYTHON_EXITS, "waited", call) == ["ran"]


A_DAEMON_THREADS_CALL_THAT_NEVER_ENDS = r"""
import asyncio, atexit, sys, threading, time
import wasiverse
from wasiverse._process import process

inside = threading.Event()


async def stuck():
    with process().async_call_under_way():
        inside.set()
        await asyncio.Event().wait()


def runs_forever():
    loop = asyncio.new_event_loop()
    loop.create_task(stuck())
    loop.run_forever()


def stops():
    loop = asyncio.new_event_loop()
    loop.create_task(stuck())
    loop.run_until_complete(asyncio.sleep(0.2))
    threading.Event().wait()


def blocks():
    with process().call_under_way():
        inside.set()
        threading.Event().wait()


def after(work):
    work()
    print("waited", time.monotonic() - began, flush=True)


target = {"running": runs_forever, "stopped": stops, "blocking": blocks}[sys.argv[1]]
threading.Thread(target=target, daemon=True).start()
inside.wait(60)
time.sleep(0.5)
began = time.monotonic()
if sys.argv[1] == "blocking":
    # Wasiverse's own exit handler does this wait, and one registered now runs before it.
    state = process()
    done = state.shutdown_all
    state.shutdown_all = lambda: after(done)
else:
    atexit.register(lambda: after(int))
"""


def test_a_call_on_a_daemon_thread_that_never_ends_holds_the_exit_only_so_long() -> None:
    """A call that waits on the caller's own code may never end. The exit waits for it for
    five seconds and then goes on. A call left on a loop that no longer runs is not waited for."""

    def waited(loop: str) -> float:
        (line,) = _child(A_DAEMON_THREADS_CALL_THAT_NEVER_ENDS, loop)
        return float(line.removeprefix("waited "))

    assert 4 < waited("running") < 30
    assert 4 < waited("blocking") < 30
    assert waited("stopped") < 3


A_SHUTDOWN_THAT_NEVER_ENDS_ON_A_DAEMON_THREAD = r"""
import sys, threading, time
import wasiverse
from wasiverse import Errno, Mount, Stat
from wasiverse._process import process

inside = threading.Event()


class Stuck:
    def stat(self, path):
        return Stat("dir") if path == "/" else Errno.ENOENT

    def list(self, path):
        return []

    def read(self, path):
        return Errno.ENOENT

    def write(self, path, data):
        if data:
            inside.set()
            threading.Event().wait()

    def mkdir(self, path):
        return Errno.EROFS

    remove = rmdir = mkdir

    def rename(self, old, new):
        return Errno.EROFS


def work():
    s = wasiverse.open_session("python", mounts=[Mount(Stuck(), "/m", writable=True)])
    s.run("import atexit\natexit.register(lambda: open('/m/x', 'w').write('late'))")
    s.close() if sys.argv[1] == "close" else s.run("exit()")


threading.Thread(target=work, daemon=True).start()
inside.wait(60)
done = process().shutdown_all


def timed():
    began = time.monotonic()
    done()
    print("waited", time.monotonic() - began, flush=True)


process().shutdown_all = timed
"""


@pytest.mark.parametrize("how", ["close", "quit"])
def test_a_shutdown_on_a_daemon_thread_that_never_ends_holds_the_exit_only_so_long(
    artifacts_ready: Path, how: str
) -> None:
    """A session ends on a daemon thread, and a mount never answers its shutdown. The exit asks
    the session to close as it does every open one, waits for the thread in it a few seconds,
    and goes on. The process ends with its own exit code."""
    (line,) = _child(A_SHUTDOWN_THAT_NEVER_ENDS_ON_A_DAEMON_THREAD, how)
    assert 4 < float(line.removeprefix("waited ")) < 30


A_WAIT_ON_A_TOOL_AS_THE_MAIN_THREAD_ENDS = r"""
import asyncio, atexit, sys, threading, time
import wasiverse
from wasiverse.tools import tool

kind, thread = sys.argv[1:]
inside, said = threading.Event(), threading.Event()


def say(line):
    # In one write, since two threads may say something at once.
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


@tool
async def holds() -> int:
    "Never answers."
    inside.set()
    await asyncio.Event().wait()


async def gate(call):
    if kind == "gate":
        inside.set()
        await asyncio.Event().wait()
    return True


CODE = "from host import tools\ntools.holds()"


async def main():
    if kind == "session":
        s = wasiverse.open_session("python", tools=[holds], timeout_s=None)
        r = await s.run_async(CODE)
    else:
        r = await wasiverse.run_async(
            "python", ["-c", CODE], tools=[holds], gate=gate, timeout_s=None
        )
    say(r.stopped)
    said.set()


threading.Thread(target=asyncio.run, args=(main(),), daemon=thread == "daemon").start()
inside.wait(60)
began = time.monotonic()


@atexit.register
def ended():
    said.wait(30)
    say("quick" if time.monotonic() - began < 3 else "slow")
"""


@pytest.mark.parametrize("thread", ["daemon", "waited"])
@pytest.mark.parametrize("kind", ["run", "gate", "session"])
def test_an_async_call_that_waits_on_a_tool_is_stopped_as_the_main_thread_ends(
    artifacts_ready: Path, kind: str, thread: str
) -> None:
    """An async call waits on a tool or a gate that never answers as the main thread ends. The
    stop ends that wait, so the call ends `cancelled` at once and the process exits, whether the
    call is on a daemon thread or on one Python waits for."""
    assert _child(A_WAIT_ON_A_TOOL_AS_THE_MAIN_THREAD_ENDS, kind, thread) == ["cancelled", "quick"]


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
