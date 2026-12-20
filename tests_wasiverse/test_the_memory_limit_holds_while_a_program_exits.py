"""A run's memory limit holds through the end of a `python` program, and the end costs no more
memory than the program's own work did.

At its end, the program stops giving memory back, since the instance is about to be thrown
away. A small allowance bounds what it keeps that way: past it, what was kept is given back and
memory is reused as before. So a finalizer that makes and drops a large buffer many times ends
under a limit far smaller than the sum of its buffers, as it would if the same loop ran before
the end. And the limit is not lifted at the end: a finalizer that keeps more than the limit
allows meets MemoryError, as Python does, and the run still ends normally.
"""

from __future__ import annotations

from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

MIB = 1 << 20
# The limit the program's end is held to: room for Python's start and a few MiB more.
LIMIT = 64 * MIB

# Five hundred buffers of 1 MiB, each dropped before the next is made: 500 MiB in all, made in
# a finalizer that runs at the program's end, or in the program's own body.
AT_THE_END = (
    "class F:\n"
    "    def __del__(self):\n"
    "        for _ in range(500):\n"
    "            b = bytearray(1 << 20)\n"
    "            del b\n"
    "f = F()\n"
)
BEFORE_THE_END = "for _ in range(500):\n    b = bytearray(1 << 20)\n    del b\n"
# A finalizer that keeps 64 buffers of 1 MiB at once.
KEEPS = (
    "class F:\n"
    "    def __del__(self):\n"
    "        self.kept = [bytearray(1 << 20) for _ in range(64)]\n"
    "        print('kept')\n"
    "f = F()\n"
)


def _run(code: str, tmp_path: Path) -> wasiverse.Completed:
    return wasiverse.run("python", ["-c", code], root=tmp_path, max_memory_bytes=LIMIT)


def test_a_finalizer_that_makes_and_drops_500_mib_ends_under_a_64_mib_limit(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    before = _run(BEFORE_THE_END, tmp_path)
    assert (before.exit_code, before.stopped) == (0, None), before.stderr[-600:]
    done = _run(AT_THE_END, tmp_path)
    assert (done.exit_code, done.stopped) == (0, None), done.stderr[-600:]
    assert b"Error" not in done.stderr, done.stderr[-600:]


def test_a_finalizer_that_keeps_more_than_the_limit_meets_memory_error_and_the_run_ends(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    done = _run(KEEPS, tmp_path)
    assert (done.exit_code, done.stopped) == (0, None), done.stderr[-600:]
    assert done.stdout == b""
    err = done.stderr.decode(errors="replace")
    assert "Exception ignored" in err and "MemoryError" in err, err[-600:]
