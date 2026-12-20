"""A session's turns read one clock: `time.monotonic()` in a later turn is never earlier than in
an earlier one, and it counts the time between turns, as one native process's clock does."""

from __future__ import annotations

import time
from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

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
