"""A program that sleeps in an async call holds no thread of the executor, and still stops where
a program that computes does."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

NAP = "import time\nt = time.monotonic()\ntime.sleep({0})\nprint(time.monotonic() - t >= {0})"


@pytest.fixture
def one_thread() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(max_workers=1) as pool:
        yield pool


def test_a_run_goes_ahead_while_others_sleep(
    artifacts_ready: Path, one_thread: ThreadPoolExecutor
) -> None:
    async def main() -> tuple[list[str], list[bytes]]:
        ended: list[str] = []

        async def run(name: str, code: str) -> bytes:
            done = await wasiverse.run_async("python", ["-c", code], executor=one_thread)
            ended.append(name)
            return done.stdout

        sleepers = [asyncio.create_task(run("sleeper", NAP.format(2))) for _ in range(3)]
        await asyncio.sleep(0.5)
        quick = await run("quick", "print('quick')")
        return ended, [quick, *await asyncio.gather(*sleepers)]

    started = time.monotonic()
    ended, output = asyncio.run(main())
    assert ended[0] == "quick"
    assert output == [b"quick\n", b"True\n", b"True\n", b"True\n"]
    # One after the other, the three would take 6 seconds.
    assert time.monotonic() - started < 5


def test_a_turn_goes_ahead_while_another_session_sleeps(
    artifacts_ready: Path, one_thread: ThreadPoolExecutor
) -> None:
    async def main(a: wasiverse.Session, b: wasiverse.Session) -> tuple[bool, bytes, bytes]:
        sleeper = asyncio.create_task(a.run_async(NAP.format(2), executor=one_thread))
        await asyncio.sleep(0.3)
        quick = await b.run_async("print('quick')", executor=one_thread)
        slept_on = not sleeper.done()
        return slept_on, quick.stdout, (await sleeper).stdout

    with wasiverse.open_session("python") as a, wasiverse.open_session("python") as b:
        assert asyncio.run(main(a, b)) == (True, b"quick\n", b"True\n")
        assert a.run("t > 0").stdout == b"True\n"


def test_a_time_limit_ends_a_sleep(artifacts_ready: Path) -> None:
    async def main(session: wasiverse.Session) -> list[wasiverse.Completed]:
        code = NAP.format(60)
        return [
            await wasiverse.run_async("python", ["-c", code], timeout_s=1),
            await session.run_async(code, timeout_s=1),
        ]

    started = time.monotonic()
    with wasiverse.open_session("python") as session:
        done = asyncio.run(main(session))
    assert [(d.stopped, d.stdout) for d in done] == [("timeout", b"")] * 2
    assert 2 <= time.monotonic() - started < 10


def test_a_session_s_lifetime_ends_a_sleep(artifacts_ready: Path) -> None:
    started = time.monotonic()
    session = wasiverse.open_session("python", lifetime_s=1)
    done = asyncio.run(session.run_async(NAP.format(60)))
    assert (done.stopped, session.ended_reason) == ("timeout", "lifetime")
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("kind", ["run", "turn"])
def test_a_cancelled_task_leaves_a_sleep_at_once(artifacts_ready: Path, kind: str) -> None:
    async def main(session: wasiverse.Session) -> float:
        code = NAP.format(60)
        task = asyncio.create_task(
            wasiverse.run_async("python", ["-c", code])
            if kind == "run"
            else session.run_async(code)
        )
        await asyncio.sleep(1)
        assert not task.done()
        asked = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - asked

    with wasiverse.open_session("python") as session:
        assert asyncio.run(main(session)) < 5
        assert session.ended_reason == (None if kind == "run" else "cancelled")


def test_a_close_from_another_thread_ends_a_turn_that_sleeps(artifacts_ready: Path) -> None:
    session = wasiverse.open_session("python")
    timer = threading.Timer(1, session.close)
    started = time.monotonic()
    timer.start()
    with pytest.raises(wasiverse.SessionEnded):
        asyncio.run(session.run_async(NAP.format(60)))
    assert time.monotonic() - started < 10
    assert session.ended_reason == "closed"


def test_a_blocking_call_sleeps_as_long_as_it_is_asked(artifacts_ready: Path) -> None:
    started = time.monotonic()
    assert wasiverse.run("python", ["-c", NAP.format(0.3)]).stdout == b"True\n"
    assert time.monotonic() - started >= 0.3
